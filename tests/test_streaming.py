import unittest

from vg.streaming import rewrite_m3u8_for_proxy


class RewriteM3u8ForProxyTests(unittest.TestCase):
    def test_rewrites_uri_attributes_and_media_lines(self) -> None:
        text = (
            '#EXTM3U\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,URI="audio/en.m3u8"\n'
            '#EXT-X-I-FRAME-STREAM-INF:URI="iframe.m3u8"\n'
            '#EXTINF:1,\n'
            'segments/000.ts\n'
        )

        body = rewrite_m3u8_for_proxy(
            text,
            "master/index.m3u8",
            "video-id",
            r"D:\\",
            "op-1",
        )

        self.assertIn('URI="/hls/video-id/file?rel=master%2Faudio%2Fen.m3u8', body)
        self.assertIn('URI="/hls/video-id/file?rel=master%2Fiframe.m3u8', body)
        self.assertIn('/hls/video-id/file?rel=master%2Fsegments%2F000.ts', body)

    def test_keeps_external_uri_attribute(self) -> None:
        text = '#EXT-X-MEDIA:TYPE=AUDIO,URI="https://example.test/audio.m3u8"\n'

        body = rewrite_m3u8_for_proxy(text, "index.m3u8", "video-id")

        self.assertIn('URI="https://example.test/audio.m3u8"', body)


if __name__ == "__main__":
    unittest.main()
