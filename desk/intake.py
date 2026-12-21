from django.core.exceptions import RequestDataTooBig
from django.core.files.uploadhandler import MemoryFileUploadHandler, StopUpload

MAX_BYTES = 256 * 1024


class BoundedUploadHandler(MemoryFileUploadHandler):
    """Never spill uploads onto disk, including on clients that understate their length."""

    def handle_raw_input(self, input_data, META, content_length, boundary, encoding=None):
        self.activated = True
        if content_length and content_length > MAX_BYTES + 32768:
            raise RequestDataTooBig("Upload exceeds the permitted size.")

    def receive_data_chunk(self, raw_data, start):
        if start + len(raw_data) > MAX_BYTES:
            raise StopUpload(connection_reset=False)
        return super().receive_data_chunk(raw_data, start)
