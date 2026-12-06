"""flow_api — minimal Google Flow (flow.google.com) client.

Reverse-engineered batchexecute wrapper for:
  * image generation : RPC ``ogiZ0b`` + model ``GEM_PIX_2``   (Nano Banana Pro)
  * video generation : RPC ``YhhmEf`` + model ``macaron_cookie_t2v_8s`` (Omni 1.2 Flash)
  * video status     : RPC ``jwpduf``
  * media metadata   : RPC ``as29s``

Entry point::

    python3 -m flow_api image "a blue mug on a desk"
    python3 -m flow_api video "a paper plane over a desk"
"""

from .client import (
    DEFAULT_PROJECT_ID,
    IMAGE_MODEL,
    IMAGE_RPC,
    MEDIA_FETCH_RPC,
    RECAPTCHA_SITE_KEY,
    VIDEO_MODEL,
    VIDEO_RPC,
    VIDEO_STATUS_RPC,
    FlowClient,
    FlowError,
    RecaptchaRejected,
    deframe,
)

__all__ = [
    "FlowClient",
    "FlowError",
    "RecaptchaRejected",
    "deframe",
    "IMAGE_RPC",
    "VIDEO_RPC",
    "VIDEO_STATUS_RPC",
    "MEDIA_FETCH_RPC",
    "IMAGE_MODEL",
    "VIDEO_MODEL",
    "RECAPTCHA_SITE_KEY",
    "DEFAULT_PROJECT_ID",
]
