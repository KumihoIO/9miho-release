"""9miho-owned ComfyUI nodes for the HDR remaster delivery boundary."""

from .nodes import (
    MihoPrepareHDRVideo,
    MihoSaveHDR,
    MihoTrimHDRVideo,
    MihoValidateHDRVideo,
)
from .routes import register_cleanup_route


register_cleanup_route()

NODE_CLASS_MAPPINGS = {
    "MihoValidateHDRVideo": MihoValidateHDRVideo,
    "MihoPrepareHDRVideo": MihoPrepareHDRVideo,
    "MihoTrimHDRVideo": MihoTrimHDRVideo,
    "MihoSaveHDR": MihoSaveHDR,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "MihoValidateHDRVideo": "9miho Validate HDR Source",
    "MihoPrepareHDRVideo": "9miho Prepare HDR Source",
    "MihoTrimHDRVideo": "9miho Trim HDR Video",
    "MihoSaveHDR": "9miho Save HLG Master",
}

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
