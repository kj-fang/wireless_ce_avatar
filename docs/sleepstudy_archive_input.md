# Sleep Study archive input handoff

Matt's `sleepstudy-analyze --report MODS_AI_log.7z` failed because the report resolver only opened ZIP archives. It returned `E_NO_SLEEPSTUDY_REPORT`, which suggested that the Sleep Study content was wrong. His later ZIP run completed, so the archive format was the immediate issue in the first run.

The CLI, NW page, and MCP analysis now use the same report resolver for `.html`, `.xml`, `.zip`, `.7z`, or a folder. The CLI also accepts `.zip` and `.7z` for `--logs`. A `.7z` is opened with Windows' built-in `tar.exe`; a separate 7-Zip installation is not required. Archive entries are checked for unsafe paths, links, file count, and extracted size before use. An unreadable archive returns `E_7Z_UNREADABLE`; unsafe entries return `E_7Z_UNSAFE`; size limits return `E_7Z_TOO_LARGE`; a missing tar tool returns `E_7Z_UNAVAILABLE`. An archive that opens but contains no Sleep Study report still returns `E_NO_SLEEPSTUDY_REPORT`.

Examples:

```powershell
IntelAvatar.exe sleepstudy-analyze --report "C:\case\MODS_AI_log.7z" --dry-run
IntelAvatar.exe sleepstudy-analyze --report "C:\case\sleepstudy.xml" --logs "C:\case\driver_logs.7z" --dry-run
```

`--dry-run` checks selection, archive extraction, log matching, and time windows without calling the LLM. A full run can take several minutes per session; `--session-id <id>` limits it to one session. The source change does not update an already distributed `IntelAvatar.exe`; a new build is needed before Matt can retry his original command.

Verification on this machine: a real `.7z` holding `WifiDriverIHVSession.etl.003.log` extracted and the log was discovered; a corrupt `.7z` returned `E_7Z_UNREADABLE` from the CLI. Matt's `MODS_AI_log.7z` is not present here, so its contents still need a dry-run with the new build.
