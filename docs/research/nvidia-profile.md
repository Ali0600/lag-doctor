# NVIDIA's driver settings for a game, read through NVAPI

Research date: 2026-12-03. Question: can lag-doctor record, strictly read-only and without administrator rights, the
NVIDIA driver settings that apply to the recorded game (Max Frame Rate, vertical sync, power management mode and the
like) and the global profile's, so that a change between two recordings of a game shows? Built the same day:
`lagdoctor/winapi/nvapi.py` reads them, the inventory keeps them as `nvidia_profile` (DESIGN.md, Inventory keys), and
the summary's `pc`, Compare, Results and the HTML report show them. Section 7 has what that reader measured on an
NVIDIA laptop.

Method: NVIDIA's NVAPI SDK, `github.com/NVIDIA/nvapi` at commit `51e5aae4bc40c3ccd3fb7d4dfd94256e7bfc496e`
("R620-Developer SDK", 2026-11-10, MIT licence). Its `nvapi.h`, `nvapi_interface.h`, `nvapi_lite_common.h`,
`nvapi_lite_salstart.h` and `NvApiDriverSettings.h` were read in copies whose git blob hashes equal that commit's tree
(`gh api repos/NVIDIA/nvapi/git/trees/<commit>` against `git hash-object`): `3a3a023c` (nvapi.h), `2d1d252d`
(nvapi_interface.h), `c9fdee57` (nvapi_lite_common.h), `c5099206` (nvapi_lite_salstart.h), `eac9de10`
(NvApiDriverSettings.h). Every id, layout and value lag-doctor uses comes from those files. NVIDIA Profile Inspector
(Orbmu2k, at `2994194`) was read for how another tool reads the same settings and for names NVIDIA's header does not
give; nothing in lag-doctor's code rests on it alone.

**Tags.**
- `[verified: …]`: read at that source in this research (file and line).
- `[measured: …]`: read on an NVIDIA laptop through lag-doctor's own reader (section 7), unelevated.
- `[third-party: …]`: another tool's code or data, not NVIDIA's.
- `[inferred]`: reasoned, not observed.
- `[unverified]`: could not be checked.

## 1. The short answer

- One library, `nvapi64.dll` in the system folder, exports `nvapi_QueryInterface`, which turns a 32-bit id into the
  address of any NVAPI function. The driver settings ("DRS") are read with a session: create it, load the settings,
  find the program's profile or take the global one, get each setting, destroy the session (section 3).
- Read-only cannot come from the library: the same lookup hands out the writes (save the settings, set a setting,
  make or delete a profile, restore defaults) and writes outside the profiles that change the displays. lag-doctor
  looks up only ten ids and refuses every other before the export is asked, and a test fails if anything in
  `lagdoctor/` names a write (section 3).
- Unelevated reads work, and a whole read takes about 0.3 s, most of it NVIDIA's LoadSettings [measured: section 7].
- A program no profile names answers `NVAPI_EXECUTABLE_NOT_FOUND` (-166), not the `NVAPI_APPLICATION_NOT_FOUND` the
  header's text names (which `NvAPI_Status` does not define). A setting a profile does not set answers
  `NVAPI_SETTING_NOT_FOUND` (-160), on the global profile as on a program's [measured: section 7].
- Nine settings are recorded, each by an id NVIDIA's header documents. Ultra Low Latency and Background Application
  Max Frame Rate have no id there, so they are not (section 6).

## 2. The library and its one export

- `nvapi64.dll` sits in the Windows system folder [measured: present on the laptop]. lag-doctor loads it by the full
  path GetSystemDirectoryW gives, never through the DLL search path, as `nvml.dll` is loaded. NVIDIA's own
  `amd64/nvapi64.lib` names `nvapi_QueryInterface` and loads the DLL from `\SystemRoot\system32\` (a byte scan of the
  .lib, made while mapping this feature); no public header declares the export. Profile Inspector binds it as a cdecl
  function taking a `uint` and returning a pointer, NULL for an unknown id [third-party: NvapiDrsWrapper.cs:466-496].
- `NVAPI_INTERFACE` is `extern __success(return == NVAPI_OK) NvAPI_Status __cdecl` [verified:
  nvapi_lite_salstart.h:813]: every function returns an `NvAPI_Status` (an int). On x64 there is one calling
  convention, so ctypes' CFUNCTYPE fits.
- `NvAPI_Initialize` "initializes the NvAPI library (if not already initialized) but always increments the
  ref-counter"; `NvAPI_Unload` "Decrements the ref-counter and when it reaches ZERO, unloads NVAPI library" and
  "must be called in pairs with NvAPI_Initialize" [verified: nvapi.h:66-117]. lag-doctor calls Unload after each read
  and then FreeLibrary, so the library does not stay mapped in the recorder [measured: section 7].

## 3. The reads lag-doctor looks up

| Function | Id | Declared |
|---|---|---|
| NvAPI_Initialize | `0x0150E828` | nvapi_interface.h:32; nvapi.h:87 |
| NvAPI_Unload | `0xD22BDD7E` | :33; nvapi.h:117 |
| NvAPI_GetErrorMessage(status, NvAPI_ShortString) | `0x6C2D048C` | :34; nvapi.h:136 (char[64], nvapi_lite_common.h:180, 237) |
| NvAPI_DRS_CreateSession(*phSession) | `0x0694D52E` | :510; nvapi.h:24737 |
| NvAPI_DRS_DestroySession(hSession) | `0xDAD9CFF8` | :511; nvapi.h:24755 |
| NvAPI_DRS_LoadSettings(hSession) | `0x375DBD6B` | :512; nvapi.h:24772 |
| NvAPI_DRS_GetCurrentGlobalProfile(hSession, *phProfile) | `0x617BFF9F` | :519; nvapi.h:24908 |
| NvAPI_DRS_GetProfileInfo(hSession, hProfile, NVDRS_PROFILE*) | `0x61CD6FD6` | :520; nvapi.h:24928 |
| NvAPI_DRS_FindApplicationByName(hSession, NvAPI_UnicodeString, *phProfile, NVDRS_APPLICATION*) | `0xEEE566B2` | :530; nvapi.h:25158 |
| NvAPI_DRS_GetSetting(hSession, hProfile, NvU32, NVDRS_SETTING*) | `0x73BF8338` | :532; nvapi.h:25199 |

The table has 33 DRS functions (nvapi_interface.h:510-542): the seven above, 15 writes and 11 other reads. The writes,
never looked up: SaveSettings `0xFCBC7E14`, LoadSettingsFromFile `0xD3EDE889` (it replaces what the session holds with
a file's), SaveSettingsToFile `0x2BE25DF8`, CreateProfile `0xCC176068`, DeleteProfile `0x17093206`,
SetCurrentGlobalProfile `0x1C89C5DF`, SetProfileInfo `0x16ABD3A9`, CreateApplication `0x4347A9DE`,
DeleteApplicationEx `0xC5EA85A1`, DeleteApplication `0x2C694BC6`, SetSetting `0x577DD202`, DeleteProfileSetting
`0xE4A26362`, RestoreAllDefaults `0x5927B094`, RestoreProfileDefault `0xFA5F6134`, RestoreProfileDefaultSetting
`0x53F0381E` [verified: nvapi_interface.h:513-541]. The other reads, not needed: FindProfileByName, EnumProfiles,
GetNumProfiles, GetApplicationInfo, EnumApplications, EnumSettings, EnumAvailableSettingIds,
EnumAvailableSettingValues, GetSettingIdFromName, GetSettingNameFromId, GetBaseProfile. The whole table holds 524
functions, many outside DRS that write (NvAPI_SetView `0x0957D7B6`, nvapi_interface.h:37), which is why the guard is an
allow-list.

## 4. Structs, versions and handles

- Handles are `NV_DECLARE_HANDLE`: a pointer to an opaque struct [verified: nvapi_lite_common.h:129; nvapi.h:24508-24509].
  `NVAPI_DRS_GLOBAL_PROFILE` is `((NvDRSProfileHandle) -1)` [verified: nvapi.h:24511], but the driver measured here
  crashed on it (section 7): lag-doctor asks for the current global profile's handle instead.
- `NvAPI_UnicodeString` is `NvU16[2048]` (`NVAPI_UNICODE_STRING_MAX`) [verified: nvapi.h:1064, 1067]; passed as a
  pointer, so lag-doctor passes a whole 4096-byte buffer, NUL-terminated.
- `MAKE_NVAPI_VERSION(typeName, ver)` is `sizeof(typeName) | ((ver) << 16)` [verified: nvapi_lite_common.h:248].
- `nvapi.h` sets `#pragma pack(push,8)` for the whole file [verified: nvapi.h:47]; `NVDRS_SETTING_V1` is inside its
  own `#pragma pack(push, 4)` [verified: nvapi.h:24606-24639]. None of the application or profile structs holds an
  8-byte member, so pack 8 lays them out as packed.

| Struct | Size | Version | Layout facts lag-doctor checks |
|---|---|---|---|
| NVDRS_SETTING_V1 (nvapi.h:24607) | 12320 | `0x00013020` (:24641) | settingId at 4100, settingType 4104, settingLocation 4108, predefined value 4120, current value 8220 (two unions of 4100 bytes: NVDRS_BINARY_SETTING is 4 + 4096, nvapi.h:24571) |
| NVDRS_APPLICATION_V1 (:24646) | 12296 | `0x00013008` (:24696) | appName at 8 |
| NVDRS_APPLICATION_V2 (:24655) | 16392 | `0x00024008` (:24697) | fileInFolder at 12296 |
| NVDRS_APPLICATION_V3 (:24666) | 16396 | `0x0003400C` (:24698) | isMetro:1, isCommandLine:1, reserved:30 in one NvU32 |
| NVDRS_APPLICATION_V4 (:24680) | 20492 | `0x0004500C` (:24699) | commandLine at 16396; `NVDRS_APPLICATION` is V4 |
| NVDRS_PROFILE_V1 (:24704) | 4116 | `0x00011014` (:24718) | gpuSupport (32 one-bit flags) at 4100, isPredefined 4104, numOfSettings 4112 |

lag-doctor sets each struct's version before a call and checks every size and these offsets as the module loads (a
raise, so `python -O` keeps it). An older driver may answer `NVAPI_INCOMPATIBLE_STRUCT_VERSION` (-9) to a newer
application struct [inferred: the error exists for "An argument's structure version is not supported",
nvapi_lite_common.h:275], so FindApplicationByName is tried with V4, then V3, V2 and V1.

`NVDRS_SETTING_TYPE` is DWORD 0, BINARY 1, STRING 2, WSTRING 3, QWORD 4, FLOAT 5 [verified: nvapi.h:24515-24523];
`NVDRS_SETTING_LOCATION` is CURRENT_PROFILE 0, GLOBAL_PROFILE 1, BASE_PROFILE 2, DEFAULT_PROFILE 3 [verified:
nvapi.h:24525-24531], "where the value in CurrentValue comes from" (nvapi.h:24614).

Status codes used [verified: nvapi_lite_common.h:266-366]: NVAPI_OK 0, NVAPI_ERROR -1, NVAPI_NO_IMPLEMENTATION -3,
NVAPI_NVIDIA_DEVICE_NOT_FOUND -6 ("No NVIDIA display driver, or NVIDIA GPU driving a display, was found."),
NVAPI_INCOMPATIBLE_STRUCT_VERSION -9, NVAPI_INVALID_USER_PRIVILEGE -137, NVAPI_SETTING_NOT_FOUND -160,
NVAPI_PROFILE_NOT_FOUND -163, NVAPI_EXECUTABLE_NOT_FOUND -166 ("Application not found in the Profile."),
NVAPI_EXECUTABLE_PATH_IS_AMBIGUOUS -182.

FindApplicationByName: "If a fully qualified path is provided, this function will always return the profile the
driver will apply upon running the application (on the path provided)"; "For best results, provide a fully qualified
path of the type c:/Folder1/Folder2/App.exe" [verified: nvapi.h:25137-25145]. Its documented return
`NVAPI_APPLICATION_NOT_FOUND` (nvapi.h:25153) is defined nowhere in `NvAPI_Status`; GetSetting documents only OK and
ERROR (nvapi.h:25193-25194). Section 7 measured what both answer.

## 5. How the values are placed

For each setting lag-doctor records the value for the game, where it came from, and the global profile's value:

- The global profile's value: GetSetting on the current global profile. Not found there means no profile sets it, so
  the driver's default applies: the header's `_DEFAULT` value (section 6) [inferred].
- The game's value: when FindApplicationByName finds a profile of its own, GetSetting on it. A value set there has
  location 0 and is the game's own [measured]; a value it gives from another location is placed by that location
  (1 or 2: the global profile; 3: the driver's default) [unverified: no profile on this laptop set one]; not found
  there, the global profile's value applies [inferred: the global profile is what a program runs on where its own
  sets nothing]. A program no profile names runs on the global profile [inferred].
- Without the game's program (`check`, or a target without an absolute exe path) only the global profile is read, and
  the record says so (scope "global").

## 6. The settings recorded

All from NvApiDriverSettings.h [verified, lines given]. The names shown follow NVIDIA's control panel where it names
the setting the same way; values are shown in words where the header names them, otherwise as a number.

| Key | Id | Header name | Values (header names) | Default |
|---|---|---|---|---|
| max_fps | FRL_FPS_ID `0x10835002` (:202) | "Frame Rate Limiter" (:72) | 0 disabled, else frames a second up to `0x3FF` (:679-681) | 0 (:683) |
| vsync | VSYNCMODE_ID `0x00A879CF` (:285) | "Vertical Sync" (:155) | PASSIVE `0x60925292`, FORCEOFF `0x08416747`, FORCEON `0x47814940`, FLIPINTERVAL2 `0x32610244`, FLIPINTERVAL3 `0x71271021`, FLIPINTERVAL4 `0x13245256`, VIRTUAL `0x18888888` (:1421-1427) | PASSIVE (:1429) |
| vsync_tear_control | VSYNCTEARCONTROL_ID `0x005A375C` (:286) | "Vertical Sync Tear Control" (:156) | DISABLE `0x96861077`, ENABLE `0x99941284` (:1433-1434) | DISABLE (:1436) |
| prerender | PRERENDERLIMIT_ID `0x007BA09E` (:271) | "Maximum pre-rendered frames" (:141) | 0 the application's, up to `0xFF` (:1322-1324) | 0 (:1326) |
| power | PREFERRED_PSTATE_ID `0x1057EB71` (:236) | "Power management mode" (:106) | ADAPTIVE 0, PREFER_MAX 1, DRIVER_CONTROLLED 2, PREFER_CONSISTENT_PERFORMANCE 3, PREFER_MIN 4, OPTIMAL_POWER 5 (:985-990) | OPTIMAL_POWER (:994) |
| shader_cache | PS_SHADERDISKCACHE_ID `0x00198FFF` (:273) | "Shader Cache" (:143) | OFF 0, ON 1 (:1337-1338) | ON (:1340) |
| shader_cache_size | PS_SHADERDISKCACHE_MAX_SIZE_ID `0x00AC8497` (:275) | "Shader disk cache maximum size" (:145) | 0 to `0xFFFFFFFF`, no unit given (:1344-1345) | `0x4000` (:1347) |
| gsync | VRR_APP_OVERRIDE_ID `0x10A879CF` (:253) | "G-SYNC" (:123) | ALLOW 0, FORCE_OFF 1, DISALLOW 2, ULMB 3, FIXED_REFRESH 4 (:1166-1170) | ALLOW (:1172) |
| optimus | SHIM_RENDERING_MODE_ID `0x10F9DC81` (:240) | "Enable application for Optimus" (:110) | bits: INTEGRATED 0, ENABLE 1, USER_EDITABLE 2, ..., AUTO_SELECT `0x10`, OVERRIDE_BIT `0x80000000` (:1018-1025) | AUTO_SELECT (:1027) |

- The shader cache's size has no unit in the header, so it is shown as its number. Profile Inspector lists `0x80` as
  "128MB" [third-party: CustomSettingNames.xml:1818-1851], which would make the default `0x4000` 16 GB [unverified].
- VIRTUAL is shown as "Fast Sync", the name Profile Inspector gives it [third-party: CustomSettingNames.xml:8467-8491];
  FLIPINTERVAL2 to 4 as "at half (a third, a quarter of) the refresh rate", Profile Inspector's "1/2 Refresh Rate".
- Adaptive VSync in NVIDIA's control panel is VSYNCTEARCONTROL ENABLE with vertical sync on [inferred]; lag-doctor
  shows the two settings as the header names them.
- Only SHIM_RENDERING_MODE's three single choices (INTEGRATED, ENABLE, AUTO_SELECT) are shown in words; any other mix
  of its bits is shown as its number.
- Left out, with no id in NVIDIA's header: Ultra Low Latency (Profile Inspector: "Ultra Low Latency - CPL State"
  `0x0005F543`, "- Enabled" `0x10835000` [third-party: CustomSettingNames.xml:6896-6929]) and Background Application
  Max Frame Rate (named in neither the header nor Profile Inspector's list). The header also documents
  APPIDLE_DYNAMIC_FRL_FPS_ID `0x10835016` "Idle Application Max FPS Limit" (:62, :192), which is not the same name and
  was not taken for it.
- Profile Inspector decrypts some settings before showing them (`DrsDecrypterService`, not read here) [third-party:
  DrsSettingsServiceBase.cs:218-221]. Which settings, and whether any recorded here, is [unverified]; such a value
  would show as a number the header does not name.

## 7. Measured with lag-doctor's reader (2026-12-03)

On an NVIDIA laptop (RTX 3070 Laptop GPU), from an unelevated process (`IsUserAnAdmin` False), through
`lagdoctor/winapi/nvapi.py`'s allowed reads only:

- **Rights.** Every read answered unelevated; nothing answered `NVAPI_INVALID_USER_PRIVILEGE`.
- **Time.** Three reads in a row: LoadSettings 267, 264 and 266 ms, the whole read (load, initialise, nine settings
  from the global profile, one lookup, unload, free) 293, 284 and 285 ms. One more through the inventory's reader:
  304 ms.
- **Unloaded.** After each read, `GetModuleHandleW("nvapi64.dll")` was NULL, and the process ran on 2 s after the
  last one.
- **No profile.** A made-up path and the Python interpreter's own path: FindApplicationByName answered -166
  (`NVAPI_EXECUTABLE_NOT_FOUND`) with backslashes and with forward slashes alike.
- **A profile.** Nine well-known non-game programs (three browsers, Windows' file manager and desktop window manager,
  a 3D tool, a media player, a streaming tool and a game launcher), each looked up at its usual install path (whether
  or not it was installed): every one found a profile, other than the global one, with backslashes and with forward
  slashes, so a predefined profile here matched by the program's file name. One browser's profile: predefined, 28 settings, one application, which
  is predefined and has no fileInFolder.
- **Settings a profile sets and does not set.** On that browser's profile, three of the nine recorded settings were
  set: PREFERRED_PSTATE 0 (ADAPTIVE), VRR_APP_OVERRIDE 1 (FORCE_OFF) and SHIM_RENDERING_MODE 0 (INTEGRATED), each
  location 0, isCurrentPredefined 1, type 0 (DWORD). The other six answered -160 (`NVAPI_SETTING_NOT_FOUND`). Over all
  128 ids the header documents: 9 set on that profile (location 0), 119 not found on it and on the global profile.
- **The global profile.** The current global profile here is predefined and holds one setting, none of the 128
  documented ids: GetSetting answered -160 for each recorded setting. So every recorded setting here is the driver's
  default, and whether a program's profile gives a setting the global profile sets with location 1 or 2, or -160, is
  [unverified]: lag-doctor handles both (section 5).
- **The global profile's stand-in handle.** GetSetting on `NVAPI_DRS_GLOBAL_PROFILE` (-1) raised an access violation
  reading `0xFFFFFFFFFFFFFFFF` (ctypes turned it into an OSError). lag-doctor never passes it.

## 8. What was built

- `winapi/nvapi.py`: the allow-list `READ_IDS` and `_query`, which refuses any other id before
  `nvapi_QueryInterface` is asked; the structs above with their sizes and offsets checked as it loads; `read(exe,
  setting_ids)`, one session per read, the application struct tried from V4 down; `Unavailable` without the library or
  with `NVAPI_NVIDIA_DEVICE_NOT_FOUND`; `NvapiError` for any other failed call; the library unloaded and freed after
  every read, also after a failure.
- `capture/inventory.py`: `nvidia_profile`, read on a thread of its own started as `collect()` begins, waited for 5 s
  at most (a call into the driver cannot be stopped); unavailable on a PC without an NVIDIA driver, never an error.
- The summary's `pc` keeps the game's values (`nvidia_settings`); Compare shows one "NVIDIA driver settings" row
  with the settings not at the driver's defaults, "-" when none is or none was read; Results names each setting that
  changed since the game's previous recording; the HTML report's This PC says where each came from.
- No rule reads them yet: `frame_cap` and `vsync_judder` are unchanged.
- Tests: `tests/test_nvapi.py` (a stand-in library behind the seams; the allow-list and the scan of `lagdoctor/`,
  each proven on planted positives), `tests/test_nvapi_live.py` (`needs("nvidia")`, this section's read), and
  `tests/conftest.py`'s `_no_real_nvidia_driver`.

## 9. Open questions

- Whether a program's profile gives a value the global profile sets (location 1 or 2) or answers -160: this laptop's
  global profile sets none of the recorded settings, and setting one would be a write.
- Which driver first takes each application struct version: the fallback was never exercised by a real driver here.
- Whether the driver applies a profile when the game starts only, so that a change made while it runs is not what it
  runs under [unverified]; lag-doctor reads the settings as the recording starts.
- Whether any recorded setting's value is stored encrypted for some profiles (section 6).

## Verification log (2026-12-03)

1. Header copies equal the pinned commit's blobs: `gh api repos/NVIDIA/nvapi/git/trees/51e5aae...` against `git
   hash-object` of each file (section heading's hashes). Match.
2. The ten read ids and the 15 write ids: nvapi_interface.h:32-34, 510-542, read line by line. Match the module's
   `READ_IDS` and the test's `WRITES`.
3. Struct sizes and versions: computed from nvapi.h:24571-24719 by hand (section 4) and by ctypes; equal.
4. Status codes: nvapi_lite_common.h:266-394. `NVAPI_APPLICATION_NOT_FOUND` is not among them (grep).
5. Setting ids, values and defaults: NvApiDriverSettings.h at the lines in section 6, each read.
6. "Background": no hit in NvApiDriverSettings.h, nvapi.h or Profile Inspector's CustomSettingNames.xml (grep, any
   case).
7. Section 7: two probe scripts through the module's allowed reads, unelevated; outputs read the same day.
