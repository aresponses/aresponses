# arcompat: shadows the real aioresponses package with the aresponses drop-in
import aresponses.aioresponses as _dropin

globals().update({k: v for k, v in vars(_dropin).items() if not k.startswith("__")})
__all__ = _dropin.__all__
__version__ = "0.7.9"
