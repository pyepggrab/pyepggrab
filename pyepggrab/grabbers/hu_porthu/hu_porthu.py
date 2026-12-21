"""The hu_porthu grabber."""

import argparse
import logging
import multiprocessing
from concurrent.futures import (
    FIRST_COMPLETED,
    Executor,
    Future,
    ProcessPoolExecutor,
    wait,
)
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from math import floor
from multiprocessing import Queue
from multiprocessing.context import BaseContext
from typing import Generic, NoReturn, TypeVar

import dns.resolver  # type: ignore[import]
import requests

from pyepggrab.__about__ import __version__
from pyepggrab.ask import ask_boolean, ask_many_boolean
from pyepggrab.configmanager import ConfigManager
from pyepggrab.grabbers.hu_porthu import rate_limit
from pyepggrab.grabbers.hu_porthu.config import (
    Channel,
    GrabberConfig,
    GrabberConfigEncoder,
)
from pyepggrab.grabbers.hu_porthu.request_proc import ProcessCtx, ProcResult
from pyepggrab.grabbers.hu_porthu.utils import (
    HOST,
    INIT_URL,
    PORT_RADIO,
    PORT_TV,
    PROGLIST_URL,
    RADIO_INIT_URL,
    RADIO_PROGLIST_URL,
    portid_to_xmlid,
    xmlid_to_portid,
)
from pyepggrab.grabbers.hu_porthu.xml_utils import (
    create_xmltvchannel,
    create_xprogramme,
)
from pyepggrab.log import Log
from pyepggrab.pyepggrab import Pyepggrab
from pyepggrab.xmltv import GEN_NAME, XmltvChannel, XmltvProgramme, XmltvTv
from pyepggrab.xmlwriter import writexml

try:
    from zoneinfo import ZoneInfo  # type: ignore # noqa: F401, RUF100
except ImportError:
    from backports.zoneinfo import ZoneInfo  # type: ignore # noqa: F401, RUF100

GRABBER_VERSION = "v4"
GRABBER_DESCRIPTION = "Hungary (port.hu)"
GRABBER_CAPABILITIES = ["baseline", "manualconfig"]
MAX_RETRIES = 3


@dataclass
class ApiLimits:
    """Limits of the port.hu API."""

    valid: bool
    start_offset: int
    start_day: int = field(init=False)
    end_offset: int
    end_day: int = field(init=False)
    channels: list[Channel]

    def __post_init__(self) -> None:
        """Post-initialize days from offsets."""
        self.start_day = self.start_offset
        self.end_day = self.end_offset + 1


@dataclass
class RetriveOptions:
    """Options to configure the retrieving process."""

    days: int
    offset: int
    slow: bool
    jobs: int
    ratelimit: int
    interval: int


T = TypeVar("T")


@dataclass
class ProcInfo(Generic[T]):
    """Information about a submitted task."""

    future: "Future[T]"
    url: str
    tries: int


def get_simple_channel_list() -> list[dict]:
    """Return the list of channels that currently supported."""
    log = Log.get_grabber_logger()
    chlist = []

    for url in [INIT_URL, RADIO_INIT_URL]:
        rsp = rate_limit.get(url, timeout=10)
        if rsp.status_code == requests.codes.OK:
            chs = rsp.json()["channels"]
            if chs:
                chlist.extend(chs)
        else:
            log.error(
                "Failed to fetch channel list from %s (HTTP %d)",
                url,
                rsp.status_code,
            )

    return chlist


def build_url_map(progjsons: list[dict]) -> dict[str | None, list[dict]]:
    """Group programs by url to save network traffic later."""
    progmap: dict[str | None, list[dict]] = {}
    for progjson in progjsons:
        key = progjson.get("film_url")

        if key not in progmap:
            progmap[key] = []

        progmap[key].append(progjson)
    return progmap


def fetch_prog_info(
    jsons: list[dict],
    options: RetriveOptions,
) -> list[XmltvProgramme]:
    """Fetch program information and create XMLTV Programme from them.

    :param jsons: programs returned by port.hu api in json format
    :param slow: query the program page to obtain extended information
    :param jobs: number of parallel processes to run if `slow` is `true`
    """
    progs: list[XmltvProgramme] = []
    log = Log.get_grabber_logger()

    if options.slow:
        progmap = build_url_map(jsons)

        log.debug("Using slow mode")
        log.debug(
            "URL statistics: %d total, %d unique, %d none",
            len(jsons),
            len(progmap),
            len(progmap.get(None, [])),
        )

        total_len = len(jsons)

        del jsons

        progs = fetch_prog_slow(options, progmap, total_len)
    else:
        progmap = {None: jsons}

    noneurls = progmap.get(None, [])
    if len(noneurls) > 0:
        log.debug("Generating urlless programs")

        progs += create_xprogramme(noneurls)

        log.debug("Generating urlless programs done")

    log.debug("Generated %d programs", len(progs))
    return progs


def fetch_prog_slow(
    options: RetriveOptions,
    progmap: dict[str | None, list[dict]],
    total_len: int,
) -> list[XmltvProgramme]:
    """Fetch program information and create XMLTV Programme from them."""
    progs: list[XmltvProgramme] = []
    log = Log.get_grabber_logger()

    total = total_len - len(progmap.get(None, []))

    log.debug("Downloading details and generating programs")

    port_ips = dns.resolver.resolve(HOST)

    if len(port_ips) == 0:
        log.critical("Failed resolve '%s'. No IP address returned.", HOST)
        return []

    if len(port_ips) < options.jobs:
        log.warning(
            "Available endpoints are less the the requested jobs (%d < %d). "
            "Only do that if you know what you are doing",
            len(port_ips),
            options.jobs,
        )

    ctx: BaseContext
    try:
        # use forkserver if available
        # saves memory on Linux platforms compared to fork
        ctx = multiprocessing.get_context("forkserver")
    except ValueError:
        ctx = multiprocessing.get_context()

    # fill a queue with alternative IP addresses for the same host
    # each process gets exactly one and uses it during its whole lifetime
    ip_queue: Queue[str] = ctx.Queue(options.jobs)
    for i in range(options.jobs):
        ip_queue.put(port_ips[i % len(port_ips)].address)

    ppe = ProcessPoolExecutor(
        max_workers=options.jobs,
        mp_context=ctx,
        initializer=ProcessCtx.init_context,
        initargs=(options.ratelimit, options.interval, ip_queue),
    )

    try:
        progs = run_detail_jobs(ppe, progmap, total)
    finally:
        ppe.shutdown(cancel_futures=True)

    log.debug("Downloading details and generating programs done")
    return progs


def run_detail_jobs(
    executor: Executor,
    progmap: dict[str | None, list[dict]],
    total: int,
) -> list[XmltvProgramme]:
    """Fetch the details of every url in `progmap` on `executor`.

    The jobs are processed in completion order, so a slow or rate limited job
    does not hold back the others. The result keeps the order of `progmap`,
    independent of the completion order and the retries.
    """
    log = Log.get_grabber_logger()

    onepercent = total / 100
    nextpercent = onepercent
    current = 0

    results: dict[str, list[XmltvProgramme]] = {}
    pending: dict[Future[ProcResult], ProcInfo[ProcResult]] = {}
    for url, data in progmap.items():
        if url:
            future = executor.submit(ProcessCtx.gen_programs, url, data)
            pending[future] = ProcInfo(future, url, 1)

    while pending:
        done, _ = wait(pending, return_when=FIRST_COMPLETED)
        for future in done:
            pinfo = pending.pop(future)
            result = future.result()

            replay_proc_logs(result)

            if result.retry and pinfo.tries < MAX_RETRIES:
                pinfo.tries += 1

                log.debug("Retrying (%d) %s", pinfo.tries, pinfo.url)

                pinfo.future = executor.submit(
                    ProcessCtx.gen_programs,
                    pinfo.url,
                    progmap[pinfo.url],
                )
                pending[pinfo.future] = pinfo
                continue

            log_if_basic_fallback(pinfo, result)

            results[pinfo.url] = result.result
            current += len(result.result)
            if current >= nextpercent:
                log.info(
                    "%d%% completed (%d/%d)",
                    int(current / onepercent),
                    current,
                    total,
                )
                nextpercent = (floor(current / onepercent) + 1) * onepercent

    return [prog for url in progmap if url for prog in results.get(url, [])]


def log_if_basic_fallback(pinfo: ProcInfo, result: ProcResult) -> None:
    """Log if the program retrieval fallen back to basic info."""
    log = Log.get_grabber_logger()
    if pinfo.tries == MAX_RETRIES:
        log.warning(
            "Max retry reached. Using basic information only. Url: %s",
            pinfo.url,
        )
    elif result.failed:
        log.error(
            "Failed to download details. Using basic information only. Url: %s",
            pinfo.url,
        )


def replay_proc_logs(result: ProcResult) -> None:
    """Replay logs generated by a subprocess."""
    log = Log.get_grabber_logger()
    for level, entry in result.logs:
        log.log(level, entry)


def check_expected_channels(
    expected_ids: list[str],
    retrieved_ids: list[str],
    day: date,
) -> None:
    """Check if the retrieved channels are same as requested.

    If they are different may indicate an error on our or on port.hu side.
    Either way the programs for these channels are going to be missing so warn about it
    """
    log = Log.get_grabber_logger()

    if len(retrieved_ids) == 0:
        log.warning("No programs received on %s", str(day))
    elif len(expected_ids) != len(retrieved_ids):
        log.warning(
            "Requested and received channel count does not match (%d != %d) "
            "for day %s",
            len(expected_ids),
            len(retrieved_ids),
            str(day),
        )

    set_exp_ids = {portid_to_xmlid(ret) for ret in expected_ids}
    set_ret_ids = set(retrieved_ids)
    if len(set_ret_ids) > 0:
        for miss in set_exp_ids - set_ret_ids:
            log.warning("Missing channel: %s, day: %s", miss, str(day))
    else:
        log.warning("No channels received, day: %s", str(day))

    for extra in set_ret_ids - set_exp_ids:
        log.warning("Extra channel: %s, day: %s", extra, str(day))


def extract_channel_prog(ch: dict) -> list[dict]:
    """Extract the list of programs on a channel from the port.hu api json."""
    ret_json: list[dict] = []
    prog: dict

    # The radio endpoint returns channel object without "programs" if there is
    # none for the selected time
    for prog in ch.get("programs", []):
        ret_json.append(prog)
    return ret_json


def add_new_progs(progjsons: list[dict], expectedday: date, ch: dict) -> None:
    """Add new programs on `ch` to `progjsons` if they are on the `expectedday`."""
    log = Log.get_grabber_logger()

    for progjson in extract_channel_prog(ch):
        if "start_datetime" in progjson:
            start_date = datetime.fromisoformat(progjson["start_datetime"]).date()
            if start_date == expectedday:
                progjsons.append(progjson)
            else:
                log.debug(
                    "Program start time is outside of the day. "
                    "Skipped. day: %s, program: %s (%s) - %s",
                    str(expectedday),
                    str(progjson["title"]),
                    str(progjson["id"]),
                    str(progjson["start_datetime"]),
                )
        else:
            log.warning("Invalid program. Skipped. program: %s", str(progjson))


def add_new_channel(channels: dict[str, XmltvChannel], ch: dict) -> None:
    """Add new channel (`ch`) to `channels` if not already exists."""
    xch = create_xmltvchannel(ch)
    if xch.id_ not in channels:
        channels[xch.id_] = xch


def extract_channel_data(
    jsonrsp: dict,
    expected_chan_ids: list[str],
    start_day: date,
) -> tuple[dict[str, XmltvChannel], list[dict]]:
    """Extract channels and programs from port.hu api response.

    Take day boundaries into account to conform with XMLTV requirements
    (port.hu not keeping exact boundaries)
    """
    channels: dict[str, XmltvChannel] = {}
    progjsons: list[dict] = []
    day = start_day
    for dayprog in jsonrsp.values():
        day_channels: dict[str, XmltvChannel] = {}
        for ch in dayprog["channels"]:
            add_new_channel(day_channels, ch)
            add_new_progs(progjsons, day, ch)
        check_expected_channels(expected_chan_ids, list(day_channels), day)
        channels = {**day_channels, **channels}
        day += timedelta(days=1)
    return channels, progjsons


def get_api_limits() -> ApiLimits:
    """Retrieve the current state of the API."""
    valid = True
    start_offset = -365
    end_offset = 365
    channels: list[Channel] = []

    for url in [INIT_URL, RADIO_INIT_URL]:
        response = rate_limit.get(url, timeout=10)
        if response.status_code != requests.codes.OK:
            valid = False
            continue

        resp_json: dict = response.json()

        j_days = resp_json.get("daysDate")
        if j_days and len(j_days) > 0:
            today = datetime.now(ZoneInfo("Europe/Budapest")).date()
            start_offset = max(
                (datetime.fromisoformat(j_days[0]).date() - today).days,
                start_offset,
            )
            end_offset = min(
                (datetime.fromisoformat(j_days[-1]).date() - today).days,
                end_offset,
            )
        else:
            valid = False

        j_channels = resp_json.get("channels")
        if j_channels:
            for ch in j_channels:
                conf_ch = ch_to_configchannel(ch)
                if conf_ch.id_ in [None, ""]:
                    valid = False
                channels.append(conf_ch)

    return ApiLimits(
        valid,
        start_offset,
        end_offset,
        channels,
    )


def retrive_channeldata(
    url: str,
    chan_ids: list[str],
    days: int,
    offset: int,
) -> tuple[dict[str, XmltvChannel], list[dict]]:
    """Retrive channels and progjsons."""
    log = Log.get_grabber_logger()

    dateformat = "%Y-%m-%d"
    date_from = datetime.now(ZoneInfo("Europe/Budapest")).date() + timedelta(
        days=offset,
    )
    date_to = date_from + timedelta(days=days)

    log.info(
        "retrieving programs from %s to %s for %d channel(s)",
        date_from.strftime(dateformat),
        date_to.strftime(dateformat),
        len(chan_ids),
    )

    response = rate_limit.get(
        url,
        params={
            "channel_id[]": chan_ids,
            "i_datetime_from": date_from.strftime(dateformat),
            "i_datetime_to": date_to.strftime(dateformat),
        },
        timeout=150,
    )

    channels: dict[str, XmltvChannel] = {}
    progjsons: list[dict] = []
    if response.status_code == requests.codes.OK:
        channels, progjsons = extract_channel_data(response.json(), chan_ids, date_from)
    else:
        log.error(
            "Failed to retrieve programs from %s (HTTP %d)",
            response.url,
            response.status_code,
        )

    log.debug("Retrieved %d programs on %d channel(s)", len(progjsons), len(channels))

    return channels, progjsons


def retrieve_guide(chan_ids: list[str], options: RetriveOptions) -> XmltvTv:
    """Retrieve guide from port.hu api.

    :param chan_ids: channel ids to be retrieved (port.hu id format (tvchannel-*))
    :param options: `RetriveOptions` object
    """
    log = Log.get_grabber_logger()

    channels: dict[str, XmltvChannel] = {}
    progjsons: list[dict] = []

    for url, chans in [
        (PROGLIST_URL, [ch for ch in chan_ids if ch.startswith(PORT_TV)]),
        (RADIO_PROGLIST_URL, [ch for ch in chan_ids if ch.startswith(PORT_RADIO)]),
    ]:
        if not chans:
            continue  # port.hu answers 400 to a request without channels
        chs, pjs = retrive_channeldata(url, chans, options.days, options.offset)
        channels.update(chs)
        progjsons.extend(pjs)

    tv = XmltvTv(generator_info_name=f"{GEN_NAME} {GRABBER_VERSION} ({__version__})")
    if len(progjsons) > 0:
        try:
            progs = fetch_prog_info(progjsons, options)
            tv.channels = list(channels.values())
            tv.programmes = progs
        except Exception:
            log.exception("Exception occurred while fetching programs")
    else:
        log.warning("No programs found")
        return tv

    return tv


def retrieve_channels() -> XmltvTv:
    """Retrieve every channel available on port.hu, without programs."""
    log = Log.get_grabber_logger()

    channels: dict[str, XmltvChannel] = {}
    for ch in get_simple_channel_list():
        add_new_channel(channels, ch)

    if not channels:
        log.error("No channels found")

    return XmltvTv(
        generator_info_name=f"{GEN_NAME} {GRABBER_VERSION} ({__version__})",
        channels=list(channels.values()),
    )


def ch_to_configchannel(chlistentry: dict) -> Channel:
    """Convert a json channel to `Channel`."""
    chid = portid_to_xmlid(chlistentry["id"])
    return Channel(id_=chid, name=chlistentry["name"], enabled=False)


@Pyepggrab.grabber_config
def configure(
    args: argparse.Namespace,
    confman: ConfigManager[GrabberConfig],
) -> int | None:
    """Grabber configuration function.

    Creates or modifies existing configuration.
    Called by pyepggrab if `--configure` supplied
    """
    try:
        conf = confman.read_config()
    except FileNotFoundError:
        conf = GrabberConfig(options={}, channels=[])

    add_options = ask_boolean(
        "Add the current parameters to the config file?\n"
        "This causes the values in the file to be used, "
        "but can be overridden with command line parameters",
    )
    if add_options:
        conf.options = {}
        for opt in (
            "loglevel",
            "quiet",
            "output",
            "days",
            "offset",
            "slow",
            "jobs",
            "ratelimit",
            "interval",
        ):
            conf.options[opt] = getattr(args, opt)

    emptyconf = len(conf.channels) == 0
    reconf = False
    if not emptyconf:
        reconf = ask_boolean("Reconfigure channels?\nDefaults are the current settings")

    if emptyconf or reconf:
        channels = [ch_to_configchannel(ch) for ch in get_simple_channel_list()]

        channum = len(channels)
        allyes = None
        for i, ch in zip(range(1, channum + 1), channels, strict=True):
            if allyes is None:
                default = next(
                    (confc.enabled for confc in conf.channels if confc.id_ == ch.id_),
                    True,
                )
                resp = ask_many_boolean(
                    f"Include '{ch.name}' ({ch.id_}) in the guide? ({i}/{channum})",
                    default_yes=default,
                )
                ch.enabled = resp in ["yes", "all"]
                if resp == "all":
                    allyes = True
                elif resp == "none":
                    allyes = False
            else:
                ch.enabled = allyes
        conf.channels = channels

    confman.write_config(conf)
    return 0


@Pyepggrab.grabber_extraargs
def extraargs(argp: argparse.ArgumentParser) -> None:
    """Add grabber specific arguments to argparser.

    Called by pyepggrab
    """
    argp.formatter_class = argparse.ArgumentDefaultsHelpFormatter

    argp.epilog = (
        "Setting --jobs or --ratelimit too high or --interval too low "
        "may result in high resource usage and getting banned from port.hu"
    )

    # The `apiconfig` capability is not advertised, because it also requires
    # --configure-api and --stage
    argp.add_argument(
        "--list-channels",
        action="store_true",
        help=(
            "List every available channel in XMLTV format, then exit. "
            "Does not need a config file"
        ),
    )
    argp.add_argument(
        "--slow",
        action="store_true",
        help=(
            "Use a significantly slower, but more detailed mode to download the guide. "
            "This adds information like description, actors, etc"
        ),
    )
    argp.add_argument(
        "--jobs",
        type=int,
        default=1,
        help=(
            "Number of parallel processes used to download the guide. "
            "Only used in --slow mode."
        ),
    )
    argp.add_argument(
        "--ratelimit",
        type=int,
        default=1,
        help=(
            "Limits the number of request per --interval seconds. "
            "Formula: ratelimit/interval requests per second. "
            "Only used in --slow mode. Rate limit is enforced on per job basis."
        ),
    )
    argp.add_argument(
        "--interval",
        type=int,
        default=1,
        help=(
            "Sets the interval of the --ratelimit parameter. "
            "Formula: ratelimit/interval requests per second. "
            "Only used in --slow mode. Rate limit is enforced on per job basis."
        ),
    )


def calculate_default_days(limits: ApiLimits, offset: int) -> int:
    """Calculate the default day count basen on the API limits and the offset."""
    log = Log.get_grabber_logger()

    if limits.valid and limits.end_offset >= offset >= limits.start_offset:
        adv_days = limits.end_day - offset
        log.info(
            "No days specified, retrieving all currently advertised (%d)",
            adv_days,
        )
        days = adv_days
    elif limits.valid:
        log.info(
            "No days specified and offset (%d) is outside of the "
            "adverised range (%d - %d), retrieving maximum of 30 days",
            offset,
            limits.start_offset,
            limits.end_offset,
        )
        days = 30
    else:
        log.info("No days specified, retrieving maximum of 30 days")
        days = 30
    return days


@Pyepggrab.grabber_main
def main(
    args: argparse.Namespace,
    confman: ConfigManager[GrabberConfig],
) -> int | None:
    """Start grabber in normal operation (not configuring).

    Called by pyepggrab
    """
    log = Log.get_grabber_logger()

    if args.list_channels:
        tv = retrieve_channels()
        if not tv.channels or not writexml(tv, args.output):
            return 1
        return 0

    if not confman.is_config_exists():
        log.error(
            "Config file not found. "
            "Please run the script with the --configure parameter",
        )
        return 1

    conf = confman.read_config()
    enabled_ch_list = [ch for ch in conf.channels if ch.enabled]

    if log.getEffectiveLevel() <= logging.DEBUG:
        log.debug("Enabled channels:")
        for ch in conf.channels:
            if ch.enabled:
                log.debug("%s - %s", ch.id_, ch.name)

    limits = get_api_limits()

    if not limits.valid:
        log.warning(
            "Failed to retrieve the API limits. "
            "This may indicate changed API or error in communication",
        )
    else:
        chlimit_ids = [ch.id_ for ch in limits.channels]
        for en_ch in enabled_ch_list:
            if en_ch.id_ not in chlimit_ids:
                log.warning(
                    "Channel '%s'(%s) not available on the API. (Maybe temporary)",
                    en_ch.name,
                    en_ch.id_,
                )

    offset = args.offset
    days = args.days
    if days is None:
        days = calculate_default_days(limits, offset)

    if limits.valid and (
        offset < limits.start_offset or offset + days > limits.end_day
    ):
        log.info(
            "Specified days (%d - %d) are outside of the advertised range (%d - %d), "
            "there may not be any program outside that",
            offset,
            offset + days,
            limits.start_offset,
            limits.end_day,
        )

    enabled_ch_portids = [xmlid_to_portid(ch.id_) for ch in enabled_ch_list]

    guide = retrieve_guide(
        enabled_ch_portids,
        RetriveOptions(
            days,
            offset,
            args.slow,
            args.jobs,
            args.ratelimit,
            args.interval,
        ),
    )
    writexml(guide, args.output)
    return 0


def run(**kwargs) -> NoReturn:
    """Entrypoint to start the grabber by calling `Pyepggrab.main()`."""
    Pyepggrab.main(
        version=GRABBER_VERSION,
        description=GRABBER_DESCRIPTION,
        caps=GRABBER_CAPABILITIES,
        config_root=GrabberConfig,
        config_encoder=GrabberConfigEncoder,
        **kwargs,
    )


if __name__ == "__main__":
    run()
