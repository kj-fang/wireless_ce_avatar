from dataclasses import dataclass


@dataclass(frozen=True)
class ArchiveFields:
    customer: str
    ticket: str = ""
    note: str = ""


@dataclass(frozen=True)
class JobRequest:
    base_path: str
    driver_type: str
    win_type: str
    archive: ArchiveFields | None = None  # None = archive not requested


@dataclass(frozen=True)
class PreparedJob:
    """A validated request, resolved to concrete paths and an archive ticket."""
    target_path: str
    default_zip_name: str
    archive_kind: str | None = None  # "PDB" or "DDDPlayer"; None = no archive
    archive_ticket: dict | None = None
    staged_files: list | None = None  # explicit (source, arcname) files; None = .pdb files found by the scan


@dataclass(frozen=True)
class Progress:
    stage: str  # "scan", "zip" or "archive"
    current: int = 0
    total: int = 0
    path: str = ""
    archive_kind: str = ""


class ValidationError(Exception):
    def __init__(self, title: str, message: str, severity: str = "error", code: str = ""):
        super().__init__(message)
        self.title = title
        self.message = message
        self.severity = severity  # "warning" or "error"
        self.code = code  # machine-readable cause the page reacts to, e.g. "inbox_unreachable"


@dataclass
class JobResult:
    zip_path: str | None
    zipped_count: int
    no_files: bool
    archive_failed: bool
    archive_summary: str
    scan_errors: list

    @property
    def scan_warning(self) -> str:
        if not self.scan_errors:
            return ""
        skipped = "\n".join(self.scan_errors[:5])
        more = f"\n... and {len(self.scan_errors) - 5} more" if len(self.scan_errors) > 5 else ""
        return f"\n\nWARNING: {len(self.scan_errors)} folder(s) could not be read and were skipped:\n{skipped}{more}"

    @property
    def needs_attention(self) -> bool:
        return self.archive_failed or bool(self.scan_errors)

    def report(self) -> str:
        if self.no_files:
            return "No eligible files found. ZIP not created and nothing was archived." + self.scan_warning
        return (
            f"ZIP created successfully.\n\nFiles included: {self.zipped_count}\nSaved to: {self.zip_path}"
            f"\n\n{self.archive_summary}{self.scan_warning}"
        )
