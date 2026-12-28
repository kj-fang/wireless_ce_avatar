"""
>>> WPP parser from ETL file
>>> DDD parser from binaries
how to use?
simple way is to run this script with ETL/DDD file as output
also created BAT file so you can trigger it as right-click on the specific ETL/DDD file
need to take py, bat, tracefmt.exe (from latest wdk), TextAnalysisTool (from google)
and your favorite TAT filers file for TextAnalysisTool.
place all files in remote folder, see INF_SHARE below, which points to my folder
once running, ETL/DDD will be parsed to TXT and automatically opened with TextAnalysisTool
and your desired filters
"""

import re
import csv
import argparse
import logging
import os
import sys
import datetime
import shutil
import threading
from pathlib import Path
import subprocess
import json
from typing import Tuple
import requests
import urllib3

from configs.global_configs import app_config
from services.download_driver import anubis_share
from services.etl_parser.tool_cache import ensure_tool



def _emit(event, payload):
    # None when running headless (Handsfree CLI): log only, no web client to notify.
    if app_config.socketio is not None:
        app_config.socketio.emit(event, payload, namespace='/wpp_progress')


def emit_and_log(msg):
    log.info(msg)
    _emit('wpp_log', {'data': msg})


class WppParserError(Exception):
    """Raised when the WPP/DDD parser cannot continue."""


#: Held for the whole of one decode. A parser chdir()s the process into its
#: workspace and then copies, extracts and runs tracefmt with relative paths,
#: so two decodes at once (two web requests, a SendTo job, a Sleep Study
#: point) would read and write each other's workspace. Every entry point
#: takes this lock: wpp_ddd_parser_run() below, and callers that drive a
#: parser themselves (services/sleepstudy_pipeline.decode_wifi_etl).
DECODE_LOCK = threading.RLock()

def emit_error(msg, *, fatal=False):
    # send parser errors to the frontend without killing the worker process
    log.error(msg)
    _emit('wpp_error', {'data': str(msg), 'fatal': bool(fatal)})


# disable some warning of unverified HTTP get requests
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# pylint: disable=logging-fstring-interpolation
# sorry, but I like this way

logging.basicConfig(format="[%(asctime)s] [%(levelname)s] %(message)s")
log = logging.getLogger("WPP_DDD_parser")
log.setLevel(logging.INFO)

# defines
ARTIFACTS_SHARE = "//infs089.iil.intel.com/HOME/rf/filters"
WPP_LOG_FIX_PL = "J:/TicTac3/source/wppLogFix.pl"
LOCAL_ETL_NAME = "WifiDriverIHVSession.etl"
LOCAL_DDD_NAME = "dddLog_0.bin"
OUTPUT_TXT_NAME = "ParsedDriverLog.tmp"
OUTPUT_LOG_NAME = "ParsedDriverLog.log"
DDD_PLAYER_NAME = "DDDPlayer.exe"
LOCAL_TAT_PATH = [
    "c:/logs/my_filter.tat",  # for IT machine use
    "j:/logs/my_filter.tat",  # for server use
    "j:/TicTac3/config/my_filter.tat",  # for TicTac3 use
]

# artifacts to copy from ARTIFACTS_SHARE to local WS
FILES_TO_COPY_ETL_LIST = ["tracefmt.exe", "TextAnalysisTool.NET.exe", "roi.tat"]

FILES_TO_COPY_DDD_LIST = ["TextAnalysisTool.NET.exe", "roi.tat"]

# possible driver paths in PF
DRIVER_PATH_LIST = ["zip_listener_path", "jer_server_path", "dfs_path"]

# PF URLs
POTATO_FARM_SITE_LIST = ["potatofarm.intel.com", "potatofarm-pre.intel.com"]

# Anubis: long-term PDB archive, only consulted once PF has purged a build (~2 weeks).
# The env vars override the defaults per machine.
ANUBIS_DATA_ROOT = r"\\DESKTOP-SRO0TH3.itwn.intel.com\Shares\[Driver]\[Anubis]"
ANUBIS_SYMBOL_STORE = os.environ.get("ANUBIS_SYMBOL_STORE") or os.path.join(ANUBIS_DATA_ROOT, "SymbolStore")
# TEST ONLY: set ANUBIS_ONLY=1 to skip local cache, PF and the next-to-log file and fetch PDBs from Anubis only.
ANUBIS_ONLY = os.environ.get("ANUBIS_ONLY", "").lower() in ("1", "true", "yes")
# comp_type (PF Driver/<comp_type>/... folder) -> (Anubis product, build-id match mode).
# "contains": Anubis build version is the whole ZIP name, which embeds the Jenkins build ID.
# "exact":    Anubis build version is "<Jenkins build ID>_<WinA|WinT|...>"; WinA and WinT players share a file name, so the variant must match.
# Registrations made before the variant was recorded (bare build ID) are never used.
ANUBIS_PRODUCT_BY_COMP_TYPE = {
    "fre": ("WiFiDriver", "contains"),
    "ddd_free_logs": ("DDDPlayer", "exact"),
}


def _persistent_cache_dir() -> str:
    """Folder that survives temp cleanup for PDB / DDD-player copies:
    <avatarfiles_dir>\\pdb_cache (falls back to %LOCALAPPDATA%\\IntelAvatar)."""
    base = getattr(app_config, "avatarfiles_dir", None) or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.environ["tmp"], "IntelAvatar")
    return os.path.join(base, "pdb_cache")


def _tools_cache_dir() -> str:
    """Writable place for tools downloaded because a share has a newer copy than the one shipped."""
    return os.path.join(os.path.dirname(_persistent_cache_dir()), "tools")


# Tools shipped with AVATAR (refresh_bundled_tools.py fills this folder and versions.json).
_BUNDLED_TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools")


def _ensure_tool(name: str, share_path: str):
    return ensure_tool(name, share_path, _tools_cache_dir(), _BUNDLED_TOOLS_DIR, emit_and_log)


def _symstore_find(store: str, product: str, match_mode: str, build_id, file_name: str, variant: str = None):
    """(path, transaction id) of file_name for a build in a symstore, newest registration first, or None.

    000Admin\\history.txt maps product + build version to a transaction; that transaction's file lists
    "<name>\\<GUID+age>", which is the folder holding the PDB.
    """
    admin = os.path.join(store, "000Admin")
    build_id = str(build_id)
    if match_mode == "exact":
        wanted = f"{build_id}_{variant}".lower() if variant else build_id
        matches = lambda version: version.lower() == wanted
    else:
        build_re = re.compile(rf"(?<!\d){re.escape(build_id)}(?!\d)")
        matches = lambda version: bool(build_re.search(version))

    with open(os.path.join(admin, "history.txt"), "r", encoding="utf-8", errors="replace") as f:
        rows = [row for row in csv.reader(f) if len(row) > 6]

    for row in reversed(rows):
        txn_id, op, row_product, version = row[0], row[1], row[5], row[6]
        if op != "add" or row_product != product or not matches(version):
            continue
        try:
            with open(os.path.join(admin, txn_id), "r", encoding="utf-8", errors="replace") as f:
                entries = [entry_row[0] for entry_row in csv.reader(f) if entry_row]
        except OSError:
            continue
        for entry in entries:
            name, _, guid = entry.partition("\\")
            if name.lower() == file_name.lower() and guid:
                candidate = os.path.join(store, name, guid, name)
                if os.path.isfile(candidate):
                    return candidate, txn_id
    return None


class CacheManager:
    """
    class responsible for caching artifacts, such as PDB, DDDPlayer locally,
    so the fetching could be from local drive rather than from the network
    """

    def __init__(self, jenkins_build_id: int, os_type: str, file_name: str):
        """
        ctor for the cache manager class
        """
        # cast to str, since appears in dictionaries, better use strings
        self.__jenkins_build_id = str(jenkins_build_id)
        self.__os_type = os_type
        self.__file_name = file_name
        self.__cache_file_name = os.path.join(os.environ["tmp"], "wpp_ddd_parser_cache.json")

    def store_binary_path(self, binary_path: str) -> None:
        """
        stores the binary path in the cache DB (local json file)
        """
        orig_path = self.get_binary_path()
        if orig_path and orig_path == binary_path:
            # binary already exists
            return

        # a corrupt/empty cache is treated as empty so a new entry can replace it
        cache_file = self.__load_cache()

        # add new entry
        if self.__jenkins_build_id not in cache_file:
            cache_file[self.__jenkins_build_id] = {}

        if self.__os_type not in cache_file[self.__jenkins_build_id]:
            cache_file[self.__jenkins_build_id][self.__os_type] = {}

        # no need to check if exists, since cannot be
        cache_file[self.__jenkins_build_id][self.__os_type][self.__file_name] = binary_path

        with open(self.__cache_file_name, "w", encoding="utf-8") as f:
            # write back
            json.dump(cache_file, f, indent=4)

    def __load_cache(self) -> dict:
        """
        reads the local JSON cache file and returns its contents as a dict.
        the cache is only a performance optimization, so a missing, empty, or
        corrupt file (e.g. a prior run killed mid-write) is treated as an empty
        cache rather than raising and aborting the whole parse.
        """
        if not os.path.isfile(self.__cache_file_name):
            return {}

        try:
            with open(self.__cache_file_name, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            log.warning(f"ignoring unreadable WPP/DDD cache file {self.__cache_file_name}: {exc}")
            return {}

        # guard against a valid-JSON file whose top level is not an object
        if not isinstance(data, dict):
            log.warning(f"ignoring WPP/DDD cache file with unexpected format: {self.__cache_file_name}")
            return {}

        return data

    def get_binary_path(self) -> str:
        """
        returns the binary path from cache is exists
        if doesn't exist or not reachable, 'None' is returned
        """
        cache_file = self.__load_cache()

        try:
            # check file exists
            binary_path = cache_file[self.__jenkins_build_id][self.__os_type][self.__file_name]
            # found in cache - check if really exists in the system
            if os.path.isfile(binary_path):
                emit_and_log(f"binary is found in cache {binary_path}")
                return binary_path
            # some old traces exist in the cache, however actual binary doesn't exist
            # from the cache manager perspective, the file doesn't exist
        except (KeyError, TypeError):
            # not found
            pass

        # file not found
        return None


class Parser:
    """
    base class responsible for common parsing capabilities
    """

    def __init__(self, binary_path, local_log_file_name, files_to_copy, is_use_custom_filter, is_add_tracefmt_format):
        # create temp workspace
        self.workspace = self.__create_workspace()
        self.local_log_file_name = local_log_file_name
        self.local_log_file_name_log = f"{Path(binary_path).name}.log"
        self.binary_path = binary_path
        self.files_to_copy = files_to_copy
        self.is_use_custom_filter = is_use_custom_filter
        self.is_add_tracefmt_format = is_add_tracefmt_format
        self.pdb_name_list = []
        self.wifi_driver_job_name = "WIFI_DRV"

        # choose relevant file, based on additional formatter
        if self.is_add_tracefmt_format:
            self.parsed_txt_name = OUTPUT_LOG_NAME
        else:
            self.parsed_txt_name = OUTPUT_TXT_NAME

        emit_and_log(f"Base parser is called for {self.binary_path}")
        emit_and_log(f"workspace: {self.workspace}")
        emit_and_log(f"file_name: {self.local_log_file_name}")

    @staticmethod
    def __create_workspace() -> str:
        """
        function creates a new local temp folder to serve as workspace for this parse
        all the artifacts will be placed in this folder
        """
        # generate random folder inside %tmp% - we should have access to write there
        workspace = os.path.join(
            os.environ["tmp"], "log_parser_" + datetime.datetime.now().strftime("%y%m%d_%H%M%S_%f")
        )
        os.mkdir(workspace)
        emit_and_log(f"created new workspace: {workspace}")

        # change dir to WS
        os.chdir(workspace)

        return workspace

    def copy_artifacts_to_local_ws(self) -> None:
        """
        function copies the tools listed in FILES_TO_COPY lists to the local workspace.
        they come from the tools shipped with AVATAR; ARTIFACTS_SHARE is only checked for a newer copy
        """
        emit_and_log(f"--> preparing tools (downloaded from {ARTIFACTS_SHARE} only if it has a newer copy)")
        emit_and_log(f"<-- to {self.workspace}")

        for file_to_copy in self.files_to_copy:
            src = _ensure_tool(file_to_copy, os.path.join(ARTIFACTS_SHARE, file_to_copy))
            if not src:
                msg = f"{file_to_copy} is not available (not shipped with AVATAR and {ARTIFACTS_SHARE} is unreachable)"
                emit_error(msg, fatal=True)
                raise WppParserError(msg)
            shutil.copyfile(src, file_to_copy)
            emit_and_log(f"successfully copied {file_to_copy}")

        # copy log file
        shutil.copyfile(self.binary_path, os.path.join(self.workspace, self.local_log_file_name))

    def copy_parsed_log_to_orig_path(self) -> None:
        """
        function tries to copy the parsed log (TXT file) into the original path binary was taken from
        caution: this will not always work due to potential missing write permissions
        """
        # get the original directory
        orig_binary_directory = os.path.dirname(os.path.realpath(self.binary_path))

        # create source file
        src_file = os.path.join(self.workspace, self.parsed_txt_name)

        # create destination file
        dst_file = os.path.join(orig_binary_directory, self.local_log_file_name_log)

        # copy file to original directory
        try:
            emit_and_log("copying parsed log file to original path ..")
            shutil.copyfile(src_file, dst_file)
            # if no exception, so all is good
            emit_and_log(f"{self.local_log_file_name_log} was successfully copied to original path")
        except PermissionError:
            log.warning("there are no permissions to copy parsed file to original path")

    def __send_rest_call_to_pf(self, api_name: str, fatal: bool = True) -> dict:
        """
        function sends REST call to PF web with given API
        function returns the JSON dict provided by PF
        assumption: PF API returns JSON
        fatal=False: when no PF site answers, raise WppParserError without a fatal UI error,
        so the caller can fall back (e.g. to Anubis)
        """
        # add the token of the sys_wirelessce user
        headers = {"X-Api-Token": "ggmuaUOTsdF7Vjm7Mp4SoKmfG3NV41P8IL0zYqAOghM"}

        # for robustness, try several sites
        for pf_site in POTATO_FARM_SITE_LIST:
            url = f"https://{pf_site}/{api_name}"
            try:
                res = requests.get(url, proxies={"http": None, "https": None}, verify=False, headers=headers, timeout=60) #proxies={"http": None, "https": None},
            except requests.RequestException as exc:
                log.error("PF request failed (%s): %s; URL: %s", type(exc).__name__, exc, url)
                continue

            if res.status_code >= 400:
                log.error(
                    "PF HTTP error: %s %s; URL: %s; response URL: %s; Content-Type: %s",
                    res.status_code, res.reason, url, res.url,
                    res.headers.get("Content-Type", "(missing)"),
                )
                continue

            try:
                data = res.json()
            except ValueError:
                log.error(
                    "PF returned invalid JSON: HTTP %s; URL: %s; response URL: %s; Content-Type: %s",
                    res.status_code, url, res.url,
                    res.headers.get("Content-Type", "(missing)"),
                )
                continue

            try:
                if "builds" in data:
                    wifi_build = [x for x in data["builds"] if x["jenkins_job"] == self.wifi_driver_job_name]
                    wifi_build = sorted(wifi_build, key=lambda d: d["submission_date"], reverse=True)
                    if not wifi_build:
                        log.error("PF returned no builds matching %s; URL: %s", self.wifi_driver_job_name, url)
                        continue
                    return wifi_build[0]
                return data
            except (KeyError, TypeError) as exc:
                log.error("PF returned an invalid build response (%s); URL: %s", type(exc).__name__, url)

        message = "Failed to fetch build info from any Potato Farm site; see logs for request or response errors"
        if fatal:
            emit_error(message, fatal=True)
        else:
            log.warning(message)
        raise WppParserError(message)

    def __get_build_details(self, jenkins_build_id: str, fatal: bool = True) -> dict:
        """
        function retrieves build details from PF based on jenkins build ID
        """
        # query PF API to get more details about build ID
        return self.__send_rest_call_to_pf(
            f"api/external/get_build?jenkins_build_id={jenkins_build_id}&strict", fatal=fatal)

    def get_latest_nightly(self, fatal: bool = True) -> dict:
        """
        function retrieves latest master nightly details from PF
        """
        return self.__send_rest_call_to_pf("api/external/get_latest_nightly", fatal=fatal)

    @staticmethod
    def __get_tat_file() -> str:
        """
        return the TAT file to use
        in case tat is found in LOCAL_TAT_PATH use it, if not, use roi.tat
        """
        # check if private file found in one of the paths
        for tat_file in LOCAL_TAT_PATH:
            if os.path.exists(tat_file):
                emit_and_log(f"private TAT file found in {LOCAL_TAT_PATH} - use it")
                return LOCAL_TAT_PATH

        # use default
        emit_and_log(f"no private TAT is found in {LOCAL_TAT_PATH}, use default roi.tat")
        return "roi.tat"

    def open_log_in_text_analysis(self) -> None:
        """
        function opens parsed text in text analysis with specific tat filter
        """
        # get the TAT file to use
        tat_file = ""
        if not self.is_use_custom_filter:
            tat_file = self.__get_tat_file()

        # prepare the command
        cmd = f"TextAnalysisTool.NET.exe {self.parsed_txt_name} /Filters:{tat_file}"

        # run the process async
        emit_and_log("open text analysis")
        subprocess.Popen(cmd)

    def copy_pdb_to_ws(self, jenkins_build_id: int, os_type: str, pdb_name: str) -> None:
        """
        function copies FRE PDB file to workspace
        """
        self.__copy_driver_file_to_ws(jenkins_build_id, os_type, pdb_name, "fre")

    def copy_ddd_player_to_ws(self, jenkins_build_id: int, os_type: str) -> None:
        """
        function copies DDD player file to workspace
        """
        self.__copy_driver_file_to_ws(jenkins_build_id, os_type, DDD_PLAYER_NAME, "ddd_free_logs")

    @staticmethod
    def __get_build_days_ago(build_details: dict) -> int:
        """
        returns the number of days build was compiled
        e.g. 4 days ago (from now)
        assumption: 'submission_date' key exists in build_details
        """
        # format: 2023-01-05T20:00:56+00:00'
        submission_date = build_details["submission_date"]
        # need to remove everything after "T" since we care of date only
        submission_date = re.sub("T.*", "", submission_date)
        datetime_format = "%Y-%m-%d"
        datetime_object = datetime.datetime.strptime(submission_date, datetime_format)

        # calculate the number of days in time delta
        return (datetime.datetime.now() - datetime_object).days

    def __anubis_lookup(self, jenkins_build_id: int, file_name: str, comp_type: str, os_type: str):
        """
        path of this build's file in Anubis's Symbol Store (read-only lookup), or None.
        Never raises: a miss just means "try the next fallback".
        """
        if comp_type not in ANUBIS_PRODUCT_BY_COMP_TYPE:
            return None

        product, match_mode = ANUBIS_PRODUCT_BY_COMP_TYPE[comp_type]
        variant = os_type if match_mode == "exact" else None
        for attempt in (1, 2):
            try:
                found = _symstore_find(ANUBIS_SYMBOL_STORE, product, match_mode, jenkins_build_id, file_name, variant)
                break
            except OSError as exc:
                if attempt == 1 and anubis_share.connect():
                    continue
                log.warning(f"Anubis symbol store is not readable ({exc!r}); skipping Anubis")
                return None

        if not found:
            log.warning(f"Anubis has no record of {file_name} for build {jenkins_build_id}{' ' + variant if variant else ''}")
            return None

        store_path, transaction_id = found
        emit_and_log(f"found {file_name} in Anubis: {store_path} (transaction {transaction_id})")
        return store_path

    def __copy_driver_file_to_ws(self, jenkins_build_id: int, os_type: str, file_name: str, comp_type: str) -> None:
        """
        function find the relevant driver file and copies to workspace
        search order (stop at the first hit): local cache -> PF -> Anubis -> file next to the log
        """
        # try to get the file from cache
        file_path = None
        cache_manager = CacheManager(jenkins_build_id, os_type, file_name)
        file_path = None if ANUBIS_ONLY else cache_manager.get_binary_path()

        # get the file, in case not found in cache
        if not file_path:
            res = None
            if ANUBIS_ONLY:
                emit_and_log("ANUBIS_ONLY test mode: skipping local cache and PF")
            else:
                # only now is it worth asking PF (no PF call or network needed for a cached build)
                try:
                    res = self.__get_build_details(jenkins_build_id, fatal=False)
                except WppParserError:
                    # PF unreachable: not the end - Anubis may still have the build
                    emit_and_log("PF is unreachable - trying Anubis")

            # try to get the driver file from any of the paths below
            file_dir_path = ""

            if res:
                # print the build date
                built_days_ago = self.__get_build_days_ago(res)
                drv_branch = res["drv_branch"]
                emit_and_log(f"drv_branch: {drv_branch} [{built_days_ago} days ago]")

                for driver_path in DRIVER_PATH_LIST:
                    if driver_path in res:
                        try:
                            if os.path.isdir(res[driver_path]):
                                file_dir_path = res[driver_path]
                                break
                        except TypeError:
                            # path not found
                            pass

            if file_dir_path:
                # driver and file path found
                emit_and_log(f"driver path found: {file_dir_path}")

                # possible path list in glob format
                glob_path_list = [
                    f"Driver/{comp_type}/{os_type.upper()}/**/{file_name}",  # standard
                    f"PDB_PRV/**/{file_name}",  # attestation
                ]

                # look for the file in the path
                for file_path_glob in glob_path_list:
                    for file_file in Path(file_dir_path).rglob(file_path_glob):
                        if os.path.isfile(file_file):
                            file_path = file_file
                            # exit inner loop
                            break
                    # exit outer loop
                    if file_path:
                        break
            elif not ANUBIS_ONLY:
                log.warning(f"failed to find {file_name} inside PF folders - probably was purged")

            if not file_path:
                # PF no longer has it: ask Anubis's long-term archive before falling back
                file_path = self.__anubis_lookup(jenkins_build_id, file_name, comp_type, os_type)

            if not file_path and not ANUBIS_ONLY:
                # try to see if orig folder has file
                local_file_name = os.path.join(os.path.dirname(self.binary_path), file_name)
                if os.path.isfile(local_file_name):
                    # found local file --> good, use it
                    emit_and_log(f"found local file to use: {local_file_name}")
                    # override file path dir
                    file_path = local_file_name

            if not file_path:
                msg = f"failed to find {file_name} for build {jenkins_build_id} in PF, Anubis, or next to the log"
                emit_error(msg, fatal=True)
                raise WppParserError(msg)

        # directory cannot have multiple PDBs with same name, therefore, add _build suffix
        local_pdb_name = file_name.replace(".pdb", f"_{jenkins_build_id}.pdb")

        # Keep a persistent local copy per build: the cache used to point
        # into the per-run %TEMP% workspace, which temp cleanup removes, so
        # the 40 MB PDB came over the network share again on most runs.
        persistent = os.path.join(_persistent_cache_dir(), str(jenkins_build_id),
                                  os_type, local_pdb_name)
        if os.path.normcase(os.path.abspath(str(file_path))) != os.path.normcase(persistent):
            emit_and_log(f"{file_name} was found. Copying .. this might take several seconds")
            try:
                os.makedirs(os.path.dirname(persistent), exist_ok=True)
                shutil.copyfile(str(file_path), persistent)
                file_path = persistent
            except Exception as e:
                log.warning(f"could not store {file_name} in the persistent cache: {e}")
        else:
            emit_and_log(f"{file_name} served from the local cache")

        # copy file to local workspace (local disk -> fast)
        shutil.copyfile(str(file_path), local_pdb_name)
        emit_and_log("file was successfully copied to local workspace")

        # store in cache (the persistent copy when we have one)
        self.pdb_name_list.append(local_pdb_name)
        cache_manager.store_binary_path(
            str(file_path) if str(file_path) == persistent
            else os.path.join(self.workspace, local_pdb_name))

        del cache_manager

    def open_workspace_window(self) -> None:
        """
        function opens workspace folder
        """
        subprocess.Popen(f'explorer "{self.workspace}"')

    def run_external_formatter(self) -> None:
        """
        Stas will never get rid of perl
        """
        if self.is_add_tracefmt_format:
            os.system(f"perl {WPP_LOG_FIX_PL} {OUTPUT_TXT_NAME}")


class WppParser(Parser):
    """
    WPP parser
    """

    def __init__(self, binary_path, is_use_custom_filter, is_add_tracefmt_format):
        super().__init__(
            binary_path, LOCAL_ETL_NAME, FILES_TO_COPY_ETL_LIST, is_use_custom_filter, is_add_tracefmt_format
        )

        # local PDB if exists (needed for cases PDB is not found)
        self.__local_pdb_path = self.__get_local_pdb_path()

        emit_and_log("WPP parser is called")

    def __get_local_pdb_path(self) -> str:
        """
        returns the path for local PDB if exists
        if no, "" is returned
        """
        # pick the first one if exists (non recursive search - PDB must be in the root)
        for pdb_file in Path(self.binary_path).parent.rglob("*.pdb"):
            return str(pdb_file)

        return ""

    def __get_tracefmt_format(self) -> str:
        """
        returns the tracefmt format
        """
        if self.is_add_tracefmt_format:
            return "%4!s! [%1!s!] [%!FLAGS!] [%!LEVEL!] [%9!d!]%8!04x! [%!FUNC!] %2!s!:"
        else:
            return "%4!s! [%9!d!] [%!FLAGS!] [%!LEVEL!] [%!FUNC!]:"

    def parse_log_file(self) -> None:
        """
        function is responsible to parse the ETL file into TXT
        this is done using tracefmt.exe, part of WDK
        """
        # set ENV variable for tracefmt formatting
        os.environ["TRACE_FORMAT_PREFIX"] = self.__get_tracefmt_format()

        # generate local PDB list with ;
        pdbs_str = ";".join(self.pdb_name_list)

        # prepare the command
        # Absolute path: a bare "tracefmt.exe" relies on CreateProcess searching
        # the current directory, which NoDefaultCurrentDirectoryInExePath=1
        # (set by some launchers/harnesses) disables -> WinError 2.
        tracefmt = os.path.join(self.workspace, "tracefmt.exe")
        cmd = f'"{tracefmt}" {self.local_log_file_name} -o {OUTPUT_TXT_NAME} -nosummary -pdb {pdbs_str}'

        # run the process sync
        emit_and_log("run tracefmt to parse the ETL")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL)
        proc.wait()

        # verify output
        if os.path.isfile(OUTPUT_TXT_NAME):
            emit_and_log(f"ETL was successfully parsed into: {OUTPUT_TXT_NAME}")
        else:
            emit_error("failed to parse ETL file", fatal=True)
            raise WppParserError("failed to parse ETL file")

    def __get_build_id_and_os_type(self) -> list[tuple[int, str, str]]:
        """
        function parses ETL file and extracts some parameters from it
        returns jenkins build ID, OS type, PDB name
        """
        # list of tuples (jenkins_build_id, os_name, pdb_name)
        builds_db = []

        with open(self.local_log_file_name, "rb") as etl_file:
            # convert binary to string
            file_str = str(etl_file.read())

            # get first occurrence
            builds = [i.start() for i in re.finditer("Jenkins", file_str)]
            # walk over all indices (there can be only one though) and update the variables with highest build ID
            for start_index in builds:
                # init vars
                jenkins_build_id = 0
                os_type = ""
                pdb_name = ""

                # find some substring stating with Jenkins
                substring = file_str[start_index : (start_index + 200)]

                # C:\Jenkins\workspace\windows-wifi-driver\WIFI_DRV\104479\Source_Full\drv\
                # win_driver\Win_Driver\Miniport\WinT\obj_rel_winTx64\Netwtw10.pdb
                if match := re.findall(r"Jenkins.*\\(\d+).*(Win\w+).*\\(Netw\ww\d{2}\.pdb)", substring):
                    jenkins_build_id = int(match[0][0])
                    os_type = match[0][1]
                    pdb_name = match[0][2]
                    builds_db.append((jenkins_build_id, os_type, pdb_name))
                else:
                    log.error(f"build regex doesn't match: {substring}")

        # either one of them should exists (local PDB or build which is found)
        if not (builds_db or self.__local_pdb_path):
            emit_error("failed to find PDBs in ETL", fatal=True)
            raise WppParserError("failed to find PDBs in ETL")
        emit_and_log(f"found {len(builds_db)} PDBs: {builds_db}, local PDB path: {self.__local_pdb_path}")

        return builds_db

    def copy_parsing_artifacts(self) -> None:
        """
        function copies PDB file to local workspace
        """
        # extract the build ID and OS type from ETL
        builds_db = self.__get_build_id_and_os_type()

        if builds_db:
            # copy PDBs from all local builds
            for build in builds_db:
                jenkins_build_id, os_type, pdb_name = build
                super().copy_pdb_to_ws(jenkins_build_id, os_type, pdb_name)
        elif self.__local_pdb_path:
            local_pdb_name = Path(self.__local_pdb_path).name
            shutil.copyfile(str(self.__local_pdb_path), local_pdb_name)
            emit_and_log("local PDB was successfully copied to local workspace")

            # store in cache
            self.pdb_name_list.append(local_pdb_name)


class DddParser(Parser):
    """
    DDD parser
    """

    def __init__(self, binary_path, is_use_custom_filter, is_add_tracefmt_format):
        super().__init__(
            binary_path, LOCAL_DDD_NAME, FILES_TO_COPY_DDD_LIST, is_use_custom_filter, is_add_tracefmt_format
        )

        self.__build_id_offset = 222
        self.__build_id_length = 10
        self.__is_net_adapter_offset = 232
        self.__is_net_adapter_length = 1
        emit_and_log("DDD parser is called")

    def __get_build_details_from_ddd_bin_file(self) -> Tuple[int, str]:
        """
        read the DDD binary as raw buffer and extract the build ID and OS data
        caution: in case build ID ends with zero, function will omit it
        """
        # generate local path
        local_binary_path = os.path.join(self.workspace, self.local_log_file_name)

        # read the binary and extract build ID and OS type
        with open(local_binary_path, "rb") as f:
            f.seek(self.__build_id_offset)
            build_id_bin = f.read(self.__build_id_length)
            f.seek(self.__is_net_adapter_offset)
            is_net_adapter_bin = f.read(self.__is_net_adapter_length)

        # need to convert the binaries
        # b'18751488\x00\x00'
        if match := re.findall(r"\d+", build_id_bin.decode("ascii")):
            build_id = int(match[0])
        else:
            # cannot proceed
            emit_error("failed to find build ID in DDD binary", fatal=True)
            raise WppParserError("failed to find build ID in DDD binary")

        # b'\x01' or b'\x00'
        is_net_adapter = bool(int.from_bytes(is_net_adapter_bin, "big"))

        os_type = "WinA" if is_net_adapter else "WinT"

        return (build_id, os_type)

    def __get_build_details_using_dddplayer(self) -> Tuple[int, str]:
        """
        function parses DDD bin file and extracts the jenkins build ID and OS type
        for this, need to run latest DDD player with -info flag
        flow:
        >>> get latest nightly build, extract build ID
        >>> fetch latest DDD player, to extract the exact sha1
        >>> get the right DDD player and parse the binary
        returns (0, "") when this approach cannot be used, so the caller reads the binary header instead
        """
        if ANUBIS_ONLY:
            emit_and_log("ANUBIS_ONLY test mode: skipping the latest nightly lookup")
            return (0, "")

        # get latest nightly build details from PF server
        try:
            res = self.get_latest_nightly(fatal=False)
        except WppParserError:
            emit_and_log("PF is unreachable - reading the build ID from the DDD binary instead")
            return (0, "")

        # copy latest DDD player to workspace
        self.copy_ddd_player_to_ws(res["jenkins_build_id"], "WinT")

        # run the DDD player on the binary to extract the actual sha1 and OS type
        # it is OK to run the 'info' command on winA using winT DDD player
        # id is 0, since when binary is copied, it is renamed to be 0
        cmd = f'"{os.path.join(self.workspace, DDD_PLAYER_NAME)}" -bin . -id 0 -info'
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        res = proc.stdout.read().decode("utf-8")

        build_id = 0
        pattern = r"Build ID: (\d+)"
        if match := re.findall(pattern, res):
            build_id = int(match[0])
        else:
            log.error(f"failed to find pattern '{pattern}' in output")
            log.error(f"DDD player command: {cmd}")
            log.error(res)
            return (0, "")

        os_type = "WinT"
        pattern = r"Is NetAdapter: (\d)"
        if match := re.findall(pattern, res):
            if bool(int(match[0])):
                os_type = "WinA"
        else:
            log.error(f"failed to find pattern '{pattern}' in output")
            log.error(f"DDD player command: {cmd}")
            log.error(res)
            return (0, "")

        # all good
        emit_and_log(f"build ID: {build_id}")
        emit_and_log(f"OS type: {os_type}")
        return (build_id, os_type)

    def __get_build_id_and_os_type(self):
        """
        get the build ID and OS type from the DDD binary
        two different approaches:
        >>> [1] try to extract using latest master DDD player
        >>> [2] (if #1 doesn't work) read the DDD binary and extract from there
        """
        # try to extract using latest master DDD player
        emit_and_log("get the build ID and OS type using latest master DDD player")
        build_id, os_type = self.__get_build_details_using_dddplayer()

        # sanity check
        if build_id and os_type:
            return (build_id, os_type)

        # didn't work - try open the DDD binary and look there
        # (might not work for old binaries having different meta)
        emit_and_log("get the build ID and OS type directly from the binary")
        return self.__get_build_details_from_ddd_bin_file()

    def copy_parsing_artifacts(self) -> None:
        """
        function copies DDD player to local workspace
        """
        # extract the build ID and OS type from DDD binary
        emit_and_log("get latest master DDD player to extract sha1 from binary")
        jenkins_build_id, os_type = self.__get_build_id_and_os_type()

        # copy DDD player
        emit_and_log("copy the real DDD player now and parse the binary")
        super().copy_ddd_player_to_ws(jenkins_build_id, os_type)

    def parse_log_file(self) -> None:
        """
        function parses DDD binary to TXT by running DDDPlayer.exe
        """
        cmd = f'"{os.path.join(self.workspace, DDD_PLAYER_NAME)}" -bin . -id 0 -l FFFF07 -o .'
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        res = proc.stdout.read().decode("utf-8")

        # verify DDD was played successfully
        if "exit with success" in res:
            emit_and_log("DDD was played successfully")
        elif "DDD logs didn't record the halt flow" in res:
            emit_and_log("halt flow was not recorded, DDD was cut in the middle")
        else:
            emit_error("failed to play DDD", fatal=True)
            raise WppParserError("failed to play DDD")

        # rename file to output, since DDD player adds some suffix to file name
        res = Path(self.workspace).glob("*.LOG")
        # take the first file - there should be only one
        log_file = str(list(res)[0])
        os.rename(log_file, OUTPUT_TXT_NAME)

        emit_and_log(f"successfully created log file {OUTPUT_TXT_NAME}")


# dictionary of file names and parser handlers
# the relevant class is called based on regex match on the log file name
PARSERS_DICT = {
    r"dddLog_\d+\.bin": DddParser,  # DDD binaries
    r"WifiDriver.*\.etl": WppParser,  # WPP ETL file
}


def parse_single_binary(parser: object) -> None:
    """
    parse single binary which is DDD or driver WPP (ETL)
    gets parser class
    """
    # copy artifacts from artifacts share to local workspace
    parser.copy_artifacts_to_local_ws()

    # get the parsing artifacts needed to parse the binary
    parser.copy_parsing_artifacts()

    # parse the binary file into TXT
    parser.parse_log_file()

    # run another formatter over the parsed file
    parser.run_external_formatter()

    # GUI conveniences for the interactive desktop flow. Skipped when the
    # decode runs headlessly (Beacon, the handsfree replyer, sets AVATAR_HEADLESS_DECODE=1)
    # so no TextAnalysisTool / Explorer window pops on an unattended machine.
    if os.environ.get("AVATAR_HEADLESS_DECODE") != "1" and not app_config.silent_mode:
        # open text analysis
        parser.open_log_in_text_analysis()

        # open window with parsed logs inside
        parser.open_workspace_window()

    # copy the parsed file to the original directory (if possible)
    parser.copy_parsed_log_to_orig_path()


from utils.helpers import to_long_path as _to_long_path  # shared MAX_PATH helper


def wpp_ddd_parser_run(binary_path: str, is_use_custom_filter=False, is_add_tracefmt_format=False) -> None:
    """
    entry point for main parser script
    """
    # Normalize once at the top so every subsequent os.path/Path call uses the
    # extended-length form, avoiding MAX_PATH failures before any file is processed.
    binary_path = _to_long_path(binary_path)

    binaries_file_list = []

    # create list of all potential files to parse
    if os.path.isfile(binary_path):
        binaries_file_list.append(binary_path)
    elif os.path.isdir(binary_path):
        # in case of a directory, look for all relevant files recursively
        for file in Path(binary_path).rglob("*"):
            binaries_file_list.append(_to_long_path(str(file)))

    errors: list[str] = []

    # iterate over the list of files and parse each one of them
    for binary_file in binaries_file_list:
        # classification - find handler class
        for key, handler in PARSERS_DICT.items():
            if bool(re.search(key, binary_file)):
                if os.path.exists(binary_file):
                    # when same ETL file with .log extension might exist in the folder
                    # (due to former execution of this script)
                    # make sure to ignore it
                    parsed_log_path = Path(binary_file).parent / (Path(binary_file).name + ".log")
                    if parsed_log_path.exists():
                        emit_and_log(f"skipping {binary_file} - parsed log already exists: {parsed_log_path}")
                        break
                    if ".log" not in Path(binary_file).suffixes:
                        try:
                            # The parser works inside its own workspace via the
                            # process-wide working directory: one at a time.
                            with DECODE_LOCK:
                                cwd = os.getcwd()
                                try:
                                    parser = handler(binary_file, is_use_custom_filter, is_add_tracefmt_format)
                                    # handler class is found - run the parser
                                    parse_single_binary(parser)
                                finally:
                                    try:
                                        os.chdir(cwd)
                                    except OSError:
                                        pass
                        except WppParserError as e:
                            #log.exception(f"parser failed for {binary_file}")
                            errors.append(f"{binary_file}: {e}")
                        except Exception as e:
                            #log.exception(f"unexpected error parsing {binary_file}")
                            errors.append(f"{binary_file}: {e}")
                            emit_error(f"unexpected error parsing {binary_file}: {e}", fatal=True)
                        # go to next binary, rather to next parser
                        break

    status = 'error' if errors else 'done'
    log.info(f'wpp_complete status={status}')
    _emit('wpp_complete', {'status': status, 'errors': errors})
    if errors:
        raise WppParserError("; ".join(errors))

"""if __name__ == "__main__":
    g_parser = argparse.ArgumentParser(description="Log parser")
    g_parser.add_argument("-p", "--binary-path", type=str, required=True, help="path to the log file")
    params = g_parser.parse_args()

    emit_and_log(params)

    main(params.binary_path)

    emit_and_log("parse is over. Yang, Yang11")"""
