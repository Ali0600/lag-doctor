"""NVIDIA's driver settings reader (winapi/nvapi.py): it only reads, and it reads what NVIDIA's header says.

No test here loads the real nvapi64.dll: tests/conftest.py fails any that reaches nvapi.dll_path, and the reads go to a
stand-in library whose nvapi_QueryInterface hands out C function pointers to Python stand-ins. The real dll_path, which
only asks Windows for its system folder, is kept before that guard stands in for it, and only named or given a system
folder of the test's own. tests/test_nvapi_live.py reads the real driver, on a PC with an NVIDIA GPU only.

Every id and size below is a literal from NVIDIA's NVAPI SDK at commit 51e5aae4bc40c3ccd3fb7d4dfd94256e7bfc496e
(nvapi_interface.h, nvapi.h, nvapi_lite_common.h), never read from the module under test.
"""
from __future__ import annotations

import ast
import ctypes
import os
import re
from pathlib import Path

import pytest

from lagdoctor.winapi import nvapi

ROOT = Path(__file__).resolve().parents[1]
# The real nvapi.dll_path, kept as this module loads: tests/conftest.py's autouse guard stands in for it in every test.
REAL_DLL_PATH = nvapi.dll_path

# nvapi_interface.h:32-34 and 510-542: the functions the reader may look up, then every other DRS function.
ALLOWED = {"NvAPI_Initialize": 0x0150E828, "NvAPI_Unload": 0xD22BDD7E, "NvAPI_GetErrorMessage": 0x6C2D048C,
           "NvAPI_DRS_CreateSession": 0x0694D52E, "NvAPI_DRS_DestroySession": 0xDAD9CFF8,
           "NvAPI_DRS_LoadSettings": 0x375DBD6B, "NvAPI_DRS_GetCurrentGlobalProfile": 0x617BFF9F,
           "NvAPI_DRS_GetProfileInfo": 0x61CD6FD6, "NvAPI_DRS_FindApplicationByName": 0xEEE566B2,
           "NvAPI_DRS_GetSetting": 0x73BF8338}
# Each DRS function that changes a setting, a profile, an application or the saved settings (LoadSettingsFromFile
# replaces what the session holds with a file's): never looked up, and named nowhere in lagdoctor/.
WRITES = {"NvAPI_DRS_SaveSettings": 0xFCBC7E14, "NvAPI_DRS_LoadSettingsFromFile": 0xD3EDE889,
          "NvAPI_DRS_SaveSettingsToFile": 0x2BE25DF8, "NvAPI_DRS_CreateProfile": 0xCC176068,
          "NvAPI_DRS_DeleteProfile": 0x17093206, "NvAPI_DRS_SetCurrentGlobalProfile": 0x1C89C5DF,
          "NvAPI_DRS_SetProfileInfo": 0x16ABD3A9, "NvAPI_DRS_CreateApplication": 0x4347A9DE,
          "NvAPI_DRS_DeleteApplicationEx": 0xC5EA85A1, "NvAPI_DRS_DeleteApplication": 0x2C694BC6,
          "NvAPI_DRS_SetSetting": 0x577DD202, "NvAPI_DRS_DeleteProfileSetting": 0xE4A26362,
          "NvAPI_DRS_RestoreAllDefaults": 0x5927B094, "NvAPI_DRS_RestoreProfileDefault": 0xFA5F6134,
          "NvAPI_DRS_RestoreProfileDefaultSetting": 0x53F0381E}
OTHER_DRS_READS = {"NvAPI_DRS_FindProfileByName": 0x7E4A9A0B, "NvAPI_DRS_EnumProfiles": 0xBC371EE0,
                   "NvAPI_DRS_GetNumProfiles": 0x1DAE4FBC, "NvAPI_DRS_GetApplicationInfo": 0xED1F8C69,
                   "NvAPI_DRS_EnumApplications": 0x7FA2173A, "NvAPI_DRS_EnumSettings": 0xAE3039DA,
                   "NvAPI_DRS_EnumAvailableSettingIds": 0xF020614A,
                   "NvAPI_DRS_EnumAvailableSettingValues": 0x2EC39F90,
                   "NvAPI_DRS_GetSettingIdFromName": 0xCB7309CD, "NvAPI_DRS_GetSettingNameFromId": 0xD61CBE6E,
                   "NvAPI_DRS_GetBaseProfile": 0xDA8466A0}
# Two of the table's many writes outside the profiles (nvapi_interface.h:37-38): they change the displays.
OUTSIDE = {"NvAPI_SetView": 0x0957D7B6, "NvAPI_SetViewEx": 0x06B89E68}


# ------------------------------------------------------------------------------------ what the header says ---

def test_the_allowed_ids_are_the_headers_and_cover_seven_of_its_thirty_three_drs_functions():
    assert nvapi.READ_IDS == ALLOWED
    drs = {n for n in ALLOWED if n.startswith("NvAPI_DRS_")}
    assert len(drs) == 7 and len(drs) + len(WRITES) + len(OTHER_DRS_READS) == 33      # nvapi_interface.h:510-542
    assert not set(ALLOWED.values()) & (set(WRITES.values()) | set(OTHER_DRS_READS.values()) | set(OUTSIDE.values()))


def test_each_struct_has_the_headers_size_offsets_and_version():
    sizes = {nvapi.Setting: 12320, nvapi.ApplicationV1: 12296, nvapi.ApplicationV2: 16392,
             nvapi.ApplicationV3: 16396, nvapi.ApplicationV4: 20492, nvapi.Profile: 4116}
    assert {s: ctypes.sizeof(s) for s in sizes} == sizes
    # NVDRS_SETTING_V1 under #pragma pack(push, 4): the current value after the predefined one, each 4100 bytes
    assert (nvapi.Setting.settingId.offset, nvapi.Setting.settingLocation.offset, nvapi.Setting.current.offset) == (
        4100, 4108, 8220)
    assert nvapi.ApplicationV4.commandLine.offset == 16396 and nvapi.Profile.numOfSettings.offset == 4112
    assert ctypes.sizeof(nvapi.UnicodeString) == 4096                     # NvU16[2048], passed whole
    # MAKE_NVAPI_VERSION(type, ver) = sizeof(type) | ver << 16
    assert (nvapi.SETTING_VERSION, nvapi.PROFILE_VERSION) == (0x00013020, 0x00011014)
    assert [nvapi.version(s, v) for s, v in nvapi.APPLICATION_VERSIONS] == [0x0004500C, 0x0003400C, 0x00024008,
                                                                              0x00013008]


@pytest.mark.parametrize("layout, said", [
    ([(nvapi.Setting, 12324, {})], "Setting is 12320 bytes; NVAPI's is 12324"),
    ([(nvapi.Profile, 4116, {"numOfSettings": 4108})], "Profile.numOfSettings is at 4112; NVAPI's is at 4108"),
])
def test_a_drifted_layout_is_refused(layout, said):
    with pytest.raises(ImportError, match=re.escape(said)):
        nvapi._check_layout(layout)
    nvapi._check_layout(nvapi.LAYOUT)                                      # the module's own layout holds


def test_the_module_checks_every_struct_it_hands_the_driver_as_it_loads():
    tree = ast.parse((ROOT / "lagdoctor" / "winapi" / "nvapi.py").read_text(encoding="utf-8"))
    calls = [n.value for n in tree.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)]
    assert any(ast.unparse(c) == "_check_layout(LAYOUT)" for c in calls)
    structs = {n.name for n in tree.body if isinstance(n, ast.ClassDef)
               and any(ast.unparse(b) == "ctypes.Structure" for b in n.bases)}
    assert {s.__name__ for s, _, _ in nvapi.LAYOUT} == structs - {"BinarySetting"}   # BinarySetting lives in Setting


def test_the_recorded_settings_are_the_headers_ids_and_defaults():
    # NvApiDriverSettings.h: each id, and its enum's _DEFAULT
    assert nvapi.SETTINGS == {"max_fps": (0x10835002, 0), "vsync": (0x00A879CF, 0x60925292),
                              "vsync_tear_control": (0x005A375C, 0x96861077), "prerender": (0x007BA09E, 0),
                              "power": (0x1057EB71, 5), "shader_cache": (0x00198FFF, 1),
                              "shader_cache_size": (0x00AC8497, 0x4000), "gsync": (0x10A879CF, 0),
                              "optimus": (0x10F9DC81, 0x10)}
    assert nvapi.VALUES["vsync"][0x47814940] == "FORCEON" and nvapi.VALUES["vsync"][0x08416747] == "FORCEOFF"
    assert nvapi.VALUES["vsync_tear_control"] == {0x96861077: "DISABLE", 0x99941284: "ENABLE"}
    assert nvapi.VALUES["power"][1] == "PREFER_MAX" and nvapi.RANGES["max_fps"] == (0, 0x3FF)
    for key, (_, default) in nvapi.SETTINGS.items():                    # each default is a value the header names
        assert key in nvapi.RANGES or default in nvapi.VALUES.get(key, {}) or key == "shader_cache_size", key


# ---------------------------------------------------------------------------------------- the allow-list ---

class FakeLibrary:
    """Stands in for nvapi64.dll: nvapi_QueryInterface hands out C function pointers to the Python stand-ins in `impl`
    (by function name) and keeps every id it was asked for in `asked`; `missing` names functions it does not have."""

    def __init__(self, impl: dict, missing: tuple = ()) -> None:
        self.asked: list = []
        self._handle = 0x7FFE0000
        self._c = {name: nvapi.PROTOTYPES[name](fn) for name, fn in impl.items()}
        by_id = {fid: name for name, fid in ALLOWED.items()}

        def query(fid):                         # a plain function: _query_function sets its argtypes and restype
            self.asked.append(fid)
            name = by_id.get(fid)
            if name is None or name in missing or name not in self._c:
                return None
            return ctypes.cast(self._c[name], ctypes.c_void_p).value
        self.nvapi_QueryInterface = query


@pytest.mark.parametrize("fid", [*WRITES.values(), *OTHER_DRS_READS.values(), *OUTSIDE.values(),
                                 0x73BF8338 + 1, -1, 2 ** 32 + 0x73BF8338])
def test_a_function_outside_the_reads_is_refused_before_query_interface_is_asked(fid):
    lib = FakeLibrary({})
    qi = nvapi._query_function(lib)
    with pytest.raises(ValueError, match="only NVAPI's read functions"):
        nvapi._query(qi, fid)
    assert lib.asked == []


@pytest.mark.parametrize("fid", [True, "0x73BF8338", 0x73BF8338 * 1.0, None])
def test_an_id_that_is_not_a_number_is_refused_too(fid):
    lib = FakeLibrary({})
    with pytest.raises(ValueError):
        nvapi._query(nvapi._query_function(lib), fid)
    assert lib.asked == []


def test_each_read_is_looked_up_by_its_own_id():
    lib = FakeLibrary({"NvAPI_DRS_GetSetting": lambda *a: 0})
    assert nvapi._query(nvapi._query_function(lib), 0x73BF8338) and lib.asked == [0x73BF8338]
    with pytest.raises(nvapi.NvapiError, match="NvAPI_DRS_LoadSettings failed: this driver does not have it"):
        nvapi._query(nvapi._query_function(lib), 0x375DBD6B)


def query_reaches(tree: ast.AST) -> list[str]:
    """Where nvapi.py reaches NVAPI's function table but through _query: each call of `qi` outside _query, each call of
    _query outside _bind, and each use of the export's name outside _query_function (a docstring may name it)."""
    out = []
    docs = {id(f.body[0].value) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.ClassDef))
            and f.body and isinstance(f.body[0], ast.Expr) and isinstance(f.body[0].value, ast.Constant)}

    def walk(node: ast.AST, func: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else (
                "<lambda>" if isinstance(child, ast.Lambda) else func)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                if child.func.id == "qi" and func != "_query":
                    out.append(f"qi called in {func or 'the module'}")
                if child.func.id == "_query" and func != "_bind":
                    out.append(f"_query called in {func or 'the module'}")
            if isinstance(child, ast.Name) and child.id == "QUERY_EXPORT" and isinstance(child.ctx, ast.Load) \
                    and func != "_query_function":
                out.append(f"QUERY_EXPORT in {func or 'the module'}")
            if isinstance(child, ast.Constant) and isinstance(child.value, str) and func is not None \
                    and id(child) not in docs and "nvapi_queryinterface" in child.value.casefold():
                out.append(f"the export's name in {func}")
            walk(child, inner)
    walk(tree, None)
    return out


def test_the_reader_reaches_nvapi_only_through_its_guarded_lookup():
    tree = ast.parse((ROOT / "lagdoctor" / "winapi" / "nvapi.py").read_text(encoding="utf-8"))
    assert query_reaches(tree) == []
    query = next(f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "_query")
    first = next(s for s in query.body if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
    assert isinstance(first, ast.If) and "_ALLOWED" in ast.unparse(first.test)           # the check comes first
    assert isinstance(first.body[0], ast.Raise)


@pytest.mark.parametrize("planted, said", [
    ("def poke(qi):\n    return qi(0x577DD202)\n", ["qi called in poke"]),
    ("def again(qi):\n    return _query(qi, 0x73BF8338)\n", ["_query called in again"]),
    ("def peek(lib):\n    return getattr(lib, QUERY_EXPORT)\n", ["QUERY_EXPORT in peek"]),
    ("def peek(lib):\n    return getattr(lib, 'nvapi_QueryInterface')\n", ["the export's name in peek"]),
])
def test_the_guarded_lookup_check_finds_each_way_around_it(planted, said):
    text = (ROOT / "lagdoctor" / "winapi" / "nvapi.py").read_text(encoding="utf-8") + "\n" + planted
    assert query_reaches(ast.parse(text)) == said


# The reader's own ways in: another module that names one reaches past _query.
READER_INSIDES = ("_query", "_bind", "_query_function", "_load_library", "_free_library", "_kernel32", "_call",
                  "_read", "_setting", "_find_application", "_profile_name", "_error_text", "PROTOTYPES", "READ_IDS",
                  "_ALLOWED", "QUERY_EXPORT", "DLL_NAME")
_WRITE_NAMES = sorted((n.removeprefix("NvAPI_DRS_") for n in WRITES), key=len, reverse=True)
WRITE_NAME = re.compile(r"(?<![A-Za-z0-9])(?:NvAPI_DRS_)?(" + "|".join(_WRITE_NAMES) + r")(?![A-Za-z0-9])",
                        re.IGNORECASE)
WRITE_ID = re.compile("|".join(rf"0x0*{i:x}(?![0-9a-f])|(?<![0-9]){i}(?![0-9])" for i in WRITES.values()),
                      re.IGNORECASE)
LIBRARY = re.compile(r"nvapi64|nvapi_queryinterface", re.IGNORECASE)


def nvapi_mentions(root: Path) -> list[str]:
    """Each module under `root` that names one of NVIDIA's settings writes (by its name, with or without NvAPI_DRS_, in
    any case, or by its id in hex or decimal), and each one but winapi/nvapi.py that names NVIDIA's library or its
    export, or reaches into the reader: the reader is the one way in, and it only reads. The reader is reached through
    any name the module binds to it (`nvapi`, `from ... import nvapi as nv`, `import lagdoctor.winapi.nvapi as nv`)
    and through a dotted path ending in `.nvapi`."""
    found = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(root).as_posix()
        for m in WRITE_NAME.finditer(text):
            found.append(f"{rel} names a settings write ({m.group(1)})")
        if WRITE_ID.search(text):
            found.append(f"{rel} holds a settings write's id")
        if rel == "winapi/nvapi.py":
            continue
        if LIBRARY.search(text):
            found.append(f"{rel} names NVIDIA's library")
        tree = ast.parse(text)
        bound = {"nvapi"} | {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                             for a in n.names if a.name == "nvapi"}
        bound |= {a.asname for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
                  if a.asname and a.name.rsplit(".", 1)[-1] == "nvapi"}
        insides = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in READER_INSIDES
                   and (isinstance(n.value, ast.Name) and n.value.id in bound
                        or isinstance(n.value, ast.Attribute) and n.value.attr == "nvapi")}
        insides |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and (n.module or "").endswith(
            "nvapi") for a in n.names if a.name in READER_INSIDES}
        if insides:
            found.append(f"{rel} reaches into the reader ({', '.join(sorted(insides))})")
    return found


def test_only_the_reader_names_nvidias_library_and_nothing_names_a_settings_write():
    assert nvapi_mentions(ROOT / "lagdoctor") == []


def test_the_scan_finds_a_planted_mention(tmp_path):
    (tmp_path / "winapi").mkdir()
    (tmp_path / "winapi" / "nvapi.py").write_text('DLL = "nvapi64.dll"\nQI = "nvapi_QueryInterface"\n',
                                                  encoding="utf-8")
    plants = {
        "full.py": 'F = "NvAPI_DRS_SaveSettings"\n',
        "bare.py": "# then SetSetting on the profile\n",
        "lower.py": "f = 'restoreprofiledefaultsetting'\n",
        "hex.py": "SET = 0x577dd202\n",
        "padded.py": "SET = 0x0577DD202\n",
        "decimal.py": f"SET = {WRITES['NvAPI_DRS_SetSetting']}\n",
        "library.py": "LIB = 'C:/Windows/System32/NVAPI64.DLL'\n",
        "export.py": "QI = 'nvapi_queryinterface'\n",
        "inside.py": "from lagdoctor.winapi import nvapi\nnvapi._load_library('x')\n",
        "fromimport.py": "from lagdoctor.winapi.nvapi import _query\n",
        "alias.py": "from lagdoctor.winapi import nvapi as nv\nnv._load_library('x')\n",
        "importas.py": "import lagdoctor.winapi.nvapi as nvx\nnvx._query_function(None)\n",
        "dotted.py": "import lagdoctor.winapi.nvapi\nlagdoctor.winapi.nvapi._bind(None)\n",
        # a read's name, a longer word, a plain use of the reader (by its own name and by another), the bare word
        # "nvapi", and another module's own insides under a short name: fine
        "fine.py": ("from lagdoctor.winapi import nvapi\nr = nvapi.read(None, [])  # winapi/nvapi.py\n"
                    f"LOAD = 'NvAPI_DRS_LoadSettings'\nWORD = 'SetSettings'\nN = 9{WRITES['NvAPI_DRS_SetSetting']}9\n"
                    "from lagdoctor.winapi import nvapi as nv\nr = nv.read(None, [])\n"
                    "from lagdoctor.winapi import nvml as nm\nnm._load_library('x')\n"),
    }
    for name, text in plants.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert nvapi_mentions(tmp_path) == [
        "alias.py reaches into the reader (_load_library)",
        "bare.py names a settings write (SetSetting)", "decimal.py holds a settings write's id",
        "dotted.py reaches into the reader (_bind)",
        "export.py names NVIDIA's library", "fromimport.py reaches into the reader (_query)",
        "full.py names a settings write (SaveSettings)", "hex.py holds a settings write's id",
        "importas.py reaches into the reader (_query_function)",
        "inside.py reaches into the reader (_load_library)", "library.py names NVIDIA's library",
        "lower.py names a settings write (restoreprofiledefaultsetting)", "padded.py holds a settings write's id"]
    # the reader itself may name its library, never a write
    (tmp_path / "winapi" / "nvapi.py").write_text("SAVE = 0xFCBC7E14\n", encoding="utf-8")
    assert "winapi/nvapi.py holds a settings write's id" in nvapi_mentions(tmp_path)
    (tmp_path / "winapi" / "nvapi.py").write_text("NAME = 'NvAPI_DRS_DeleteProfile'\n", encoding="utf-8")
    assert "winapi/nvapi.py names a settings write (DeleteProfile)" in nvapi_mentions(tmp_path)


# --------------------------------------------------------------------------------------------- the reads ---

GLOBAL, OWN = 0x2000, 0x3000
GAME = "C:\\Games\\Ember Quest\\EmberQuest.exe"          # made up


class FakeDriver:
    """The read functions of a made-up driver, for FakeLibrary. `settings` maps (profile, setting id) to (value,
    location, type); `apps` maps a program's path to its profile; `versions` are the application struct versions it
    takes; `fail` maps a function name to the status it answers; `answer_as` maps a setting id to the id GetSetting
    says it answered for (its own by default). `calls` keeps each call's name in order."""

    def __init__(self, *, init=0, settings=None, apps=None, versions=(4, 3, 2, 1), fail=None, answer_as=None):
        self.init, self.versions, self.fail = init, versions, fail or {}
        self.settings = settings or {}
        self.answer_as = answer_as or {}
        self.apps = apps if apps is not None else {GAME: OWN}
        self.calls: list[str] = []
        self.tried: list[int] = []
        self.looked_up: list[str] = []
        self.names = {GLOBAL: "Base Profile", OWN: "Ember Quest"}

    def _status(self, name: str) -> int:
        self.calls.append(name)
        return self.fail.get(name, 0)

    def impl(self) -> dict:
        def initialize():
            self.calls.append("NvAPI_Initialize")
            return self.init

        def unload():
            return self._status("NvAPI_Unload")

        def error_message(rc, buf):
            text = f"made-up error {rc}".encode("ascii") + b"\0"
            ctypes.memmove(buf, text, len(text))
            return 0

        def create(ph):
            ph[0] = 0x1000
            return self._status("NvAPI_DRS_CreateSession")

        def destroy(h):
            return self._status("NvAPI_DRS_DestroySession")

        def load(h):
            return self._status("NvAPI_DRS_LoadSettings")

        def global_profile(h, ph):
            ph[0] = GLOBAL
            return self._status("NvAPI_DRS_GetCurrentGlobalProfile")

        def profile_info(h, profile, info):
            if info.contents.version != 0x00011014:
                return -9
            text = self.names[profile].encode("utf-16-le")
            ctypes.memmove(info.contents.profileName, text, len(text))
            return self._status("NvAPI_DRS_GetProfileInfo")

        def find(h, name, ph, app):
            self.looked_up.append(ctypes.wstring_at(ctypes.cast(name, ctypes.c_void_p).value))
            version = ctypes.c_uint32.from_address(app).value
            self.tried.append(version >> 16)
            if version >> 16 not in self.versions:
                return -9
            rc = self._status("NvAPI_DRS_FindApplicationByName")
            profile = self.apps.get(self.looked_up[-1])
            if rc:
                return rc
            if profile is None:
                return -166                     # NVAPI_EXECUTABLE_NOT_FOUND, what the real driver answered
            ph[0] = profile
            return 0

        def get_setting(h, profile, sid, ps):
            if ps.contents.version != 0x00013020:
                return -9
            rc = self._status("NvAPI_DRS_GetSetting")
            if rc:
                return rc
            got = self.settings.get((profile, sid))
            if got is None:
                return -160                     # NVAPI_SETTING_NOT_FOUND
            value, location, kind = got
            ps.contents.settingId = self.answer_as.get(sid, sid)
            ps.contents.settingType = kind
            ps.contents.settingLocation = location
            ps.contents.current.u32 = value
            return 0
        return {"NvAPI_Initialize": initialize, "NvAPI_Unload": unload, "NvAPI_GetErrorMessage": error_message,
                "NvAPI_DRS_CreateSession": create, "NvAPI_DRS_DestroySession": destroy, "NvAPI_DRS_LoadSettings": load,
                "NvAPI_DRS_GetCurrentGlobalProfile": global_profile, "NvAPI_DRS_GetProfileInfo": profile_info,
                "NvAPI_DRS_FindApplicationByName": find, "NvAPI_DRS_GetSetting": get_setting}


@pytest.fixture
def driver(monkeypatch, tmp_path):
    """A made-up driver behind the reader's seams: a library file that exists, the stand-in library, and FreeLibrary
    counted. Returns a function that installs a FakeDriver and gives back (driver, library, freed)."""
    dll = tmp_path / "nvapi64-stand-in.dll"
    dll.write_bytes(b"MZ")
    monkeypatch.setattr(nvapi, "dll_path", lambda: str(dll))

    def install(**kw):
        fake = FakeDriver(**{k: v for k, v in kw.items() if k != "missing"})
        lib = FakeLibrary(fake.impl(), kw.get("missing", ()))
        freed: list = []
        monkeypatch.setattr(nvapi, "_load_library", lambda path: lib if path == str(dll) else pytest.fail(path))
        monkeypatch.setattr(nvapi, "_free_library", lambda lib_: freed.append(lib_._handle))
        return fake, lib, freed
    return install


FPS, VSYNC = 0x10835002, 0x00A879CF


def test_a_read_gives_the_global_profile_and_the_games_own_and_unloads_after(driver):
    fake, lib, freed = driver(settings={(GLOBAL, FPS): (40, 0, 0), (OWN, VSYNC): (0x47814940, 0, 0)})
    got = nvapi.read(GAME, [FPS, VSYNC])
    assert got["global"] == {"name": "Base Profile", "settings": {FPS: {"value": 40, "location": 0}, VSYNC: None}}
    assert got["game"] == {"found": True, "name": "Ember Quest",
                           "settings": {FPS: None, VSYNC: {"value": 0x47814940, "location": 0}}}
    assert got["load_s"] >= 0
    assert fake.looked_up == [GAME] and fake.tried == [4]                # the full path, the newest struct first
    assert sorted(set(lib.asked)) == sorted(ALLOWED.values())             # only the reads were looked up
    assert fake.calls[0] == "NvAPI_Initialize" and fake.calls[-2:] == ["NvAPI_DRS_DestroySession", "NvAPI_Unload"]
    assert freed == [lib._handle]


def test_a_program_no_profile_names_reads_as_not_found_and_without_a_program_only_the_global_is_read(driver):
    fake, _, freed = driver(apps={})
    assert nvapi.read(GAME, [FPS])["game"] == {"found": False, "name": None, "settings": None}
    assert nvapi.read(None, [FPS])["game"] is None and len(fake.looked_up) == 1 and len(freed) == 2


@pytest.mark.parametrize("versions, tried", [((2, 1), [4, 3, 2]), ((1,), [4, 3, 2, 1]), ((3,), [4, 3])])
def test_an_older_driver_is_given_an_older_application_struct(driver, versions, tried):
    fake, _, _ = driver(versions=versions)
    assert nvapi.read(GAME, [FPS])["game"]["found"] is True and fake.tried == tried


def test_a_driver_that_takes_no_application_struct_is_an_error_and_is_still_unloaded(driver):
    fake, lib, freed = driver(versions=())
    with pytest.raises(nvapi.NvapiError, match="none of the application struct's versions") as err:
        nvapi.read(GAME, [FPS])
    assert err.value.code == -9 and fake.tried == [4, 3, 2, 1]
    assert fake.calls[-2:] == ["NvAPI_DRS_DestroySession", "NvAPI_Unload"] and freed == [lib._handle]


def test_a_pc_without_the_library_is_unavailable_and_nothing_is_loaded(monkeypatch, tmp_path):
    monkeypatch.setattr(nvapi, "dll_path", lambda: str(tmp_path / "nvapi64.dll"))
    monkeypatch.setattr(nvapi, "_load_library", lambda path: pytest.fail("loaded a library that is not there"))
    with pytest.raises(nvapi.Unavailable, match="no NVIDIA driver"):
        nvapi.read(GAME, [FPS])


def test_the_library_is_named_by_its_full_path_in_the_system_folder():
    path = REAL_DLL_PATH()                                    # GetSystemDirectoryW alone: nothing is loaded
    assert os.path.isabs(path)
    expected = os.path.join(os.environ["SystemRoot"], "System32", "nvapi64.dll")      # an independent readout
    assert os.path.normcase(path) == os.path.normcase(expected)


def test_a_read_loads_the_library_by_that_full_path_never_by_a_bare_name(monkeypatch, tmp_path):
    (tmp_path / "nvapi64.dll").write_bytes(b"MZ")
    monkeypatch.setattr(nvapi, "system_dir", lambda: str(tmp_path))      # a system folder of the test's own
    monkeypatch.setattr(nvapi, "dll_path", REAL_DLL_PATH)
    lib = FakeLibrary(FakeDriver().impl())
    given: list = []
    monkeypatch.setattr(nvapi, "_load_library", lambda path: given.append(path) or lib)
    monkeypatch.setattr(nvapi, "_free_library", lambda lib_: None)
    assert nvapi.read(None, [FPS])["global"]["name"] == "Base Profile"
    assert given == [os.path.join(str(tmp_path), "nvapi64.dll")] and os.path.isabs(given[0])


def test_the_loader_loads_exactly_the_path_it_is_given(tmp_path):
    # version.dll is in System32 and is no KnownDLL: under tmp_path there is no such file, so a load of that full path
    # fails, where a load by the bare name would find System32's copy
    with pytest.raises(FileNotFoundError):
        nvapi._load_library(str(tmp_path / "version.dll"))


def test_a_driver_that_finds_no_nvidia_gpu_is_unavailable_and_the_library_is_freed(driver):
    fake, lib, freed = driver(init=-6)
    with pytest.raises(nvapi.Unavailable, match="found no NVIDIA GPU"):
        nvapi.read(GAME, [FPS])
    assert fake.calls == ["NvAPI_Initialize"] and freed == [lib._handle]


@pytest.mark.parametrize("init", [-1, -2, -137])
def test_a_failed_start_is_an_error_with_the_drivers_words(driver, init):
    _, lib, freed = driver(init=init)
    with pytest.raises(nvapi.NvapiError, match=f"NvAPI_Initialize failed: made-up error {init}") as err:
        nvapi.read(GAME, [FPS])
    assert err.value.code == init and freed == [lib._handle]


def test_a_failed_call_is_an_error_and_the_session_and_library_are_still_let_go(driver):
    fake, lib, freed = driver(fail={"NvAPI_DRS_LoadSettings": -1})
    with pytest.raises(nvapi.NvapiError, match="NvAPI_DRS_LoadSettings failed: made-up error -1"):
        nvapi.read(GAME, [FPS])
    assert fake.calls[-2:] == ["NvAPI_DRS_DestroySession", "NvAPI_Unload"] and freed == [lib._handle]


def test_a_driver_without_one_of_the_reads_is_an_error_before_it_starts(driver):
    fake, lib, freed = driver(missing=("NvAPI_DRS_GetSetting",))
    with pytest.raises(nvapi.NvapiError, match="NvAPI_DRS_GetSetting failed: this driver does not have it"):
        nvapi.read(GAME, [FPS])
    assert fake.calls == [] and freed == [lib._handle]


def test_a_setting_that_is_no_number_reads_as_none_and_one_for_another_id_is_an_error(driver):
    driver(settings={(GLOBAL, FPS): (40, 0, 3)})                         # NVDRS_WSTRING_TYPE
    assert nvapi.read(None, [FPS])["global"]["settings"][FPS] == {"value": None, "location": 0}

    fake, _, _ = driver(settings={(GLOBAL, FPS): (40, 7, 0)})            # no such location
    with pytest.raises(nvapi.NvapiError, match="unknown location 7"):
        nvapi.read(None, [FPS])

    # asked for Max Frame Rate, it answers for vertical sync: its value would be kept as the frame rate cap
    _, lib, freed = driver(settings={(GLOBAL, FPS): (40, 0, 0)}, answer_as={FPS: VSYNC})
    with pytest.raises(nvapi.NvapiError, match=f"NvAPI_DRS_GetSetting failed: it answered for setting {VSYNC}"):
        nvapi.read(None, [FPS])
    assert freed == [lib._handle]


@pytest.mark.parametrize("exe", [GAME.encode("utf-16-le"), GAME.encode("ascii"), 1], ids=["utf16", "bytes", "int"])
def test_a_program_that_is_not_text_is_refused_before_the_library_is_loaded(driver, exe):
    fake, _, freed = driver()
    with pytest.raises(ValueError, match="the program is a path"):
        nvapi.read(exe, [FPS])
    assert fake.calls == [] and freed == []


@pytest.mark.parametrize("bad", [[True], [-1], [2 ** 32], ["0x10835002"]])
def test_a_setting_id_is_a_32_bit_number(driver, bad):
    driver()
    with pytest.raises(ValueError):
        nvapi.read(None, bad)


def test_a_program_name_goes_in_a_full_unicode_buffer():
    buf = nvapi.unicode_name(GAME)
    assert ctypes.sizeof(buf) == 4096 and ctypes.wstring_at(ctypes.addressof(buf)) == GAME
    assert nvapi.unicode_name("x" * 2047)[2047] == 0                       # room for the NUL
    for bad in ("x" * 2048, "a\0b"):
        with pytest.raises(ValueError):
            nvapi.unicode_name(bad)


def test_a_profile_name_is_read_up_to_its_nul_and_kept_short():
    assert nvapi._text(nvapi.unicode_name("Base Profile")) == "Base Profile"
    assert nvapi._text(nvapi.unicode_name("")) is None
    assert nvapi._text(nvapi.unicode_name("x" * 500)) == "x" * nvapi.MAX_NAME
    assert nvapi._text(nvapi.unicode_name("a\tb\x07c")) == "abc"


# ------------------------------------------------------------------------------------------- the test guard ---

def test_no_test_reaches_the_real_driver(_no_real_nvidia_driver):
    # tests/conftest.py answers as a PC without the driver, and would fail this test at its end for the reach
    with pytest.raises(nvapi.Unavailable):
        nvapi.read(None, [FPS])
    assert _no_real_nvidia_driver == ["a test tried to load NVIDIA's real driver library"]
    _no_real_nvidia_driver.clear()


def test_the_driver_guard_fails_a_test_that_reached_the_driver():
    from tests.conftest import nvidia_driver_guard
    mp = pytest.MonkeyPatch()
    try:
        guard = nvidia_driver_guard(mp)
        caught = next(guard)
        with pytest.raises(nvapi.Unavailable):
            nvapi.read(None, [FPS])
        assert caught == ["a test tried to load NVIDIA's real driver library"]
        with pytest.raises(AssertionError, match="a test tried to load NVIDIA's real driver library"):
            next(guard)
    finally:
        mp.undo()
