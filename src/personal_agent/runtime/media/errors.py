class ModalityUnsupportedError(Exception):
    """Media type not accepted by the store or the model role. Maps to ErrorCode.MODALITY_UNSUPPORTED."""


class MediaAccessDenied(Exception):
    """Agent is not granted this media_id. Maps to ErrorCode.MEDIA_NOT_ACCESSIBLE."""
