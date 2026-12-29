from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from configs.global_configs import app_config
from services.handsfree import analysis_mode
from utils.helpers import init_download_dir


def main() -> None:
    avatarfiles_dir, _, _ = init_download_dir()
    app_config.set_avatarfiles_dir(avatarfiles_dir)
    settings = analysis_mode.load()
    os.environ["AVATAR_INVESTIGATION_DIR"] = settings["paths"]["investigation"]
    from services.handsfree.investigation_web import main as web_main
    web_main()


if __name__ == "__main__":
    main()