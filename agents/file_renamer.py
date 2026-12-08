"""Agent wrapper for FileRenamer — OCR-based PDF renaming."""
from .base_agent import BaseAgent


class FileRenamerAgent(BaseAgent):
    key = "file_renamer"
    name = "File Renamer"

    def build_args(self, params: dict) -> list[str]:
        """Flags derived from rename-workflow.py (--dry-run, --no-email and the
        positional Drive folder).

        The folder arrives as ``folder`` / ``path`` (``office_manager.py run
        file_renamer --path X`` keeps the dashes: ``{"--path": "X"}``);
        ``forward_known_flags`` maps any of those spellings onto the script's
        positional, and a ``--dry_run`` spelling onto ``--dry-run``.
        """
        return self.forward_known_flags(params)

    def validate_environment(self):
        ok, msg = super().validate_environment()
        if not ok:
            return ok, msg
        # Check for pdfplumber
        try:
            import importlib
            importlib.import_module("pdfplumber")
        except ImportError:
            return False, (
                "pdfplumber not installed. Run: "
                "pip install pdfplumber pdf2image pytesseract --break-system-packages"
            )
        return True, "OK"
