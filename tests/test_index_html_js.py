# -*- coding: utf-8 -*-
"""index.html helpers must be extractable by name, not by neighboring source."""
from __future__ import annotations

import unittest

from tests.index_html_js import extract_index_decl, extract_index_js, read_index_html


class IndexHtmlJsExtractTests(unittest.TestCase):
    def test_extracts_function_body_without_the_next_declaration(self) -> None:
        html = read_index_html()
        source = extract_index_decl(html, "isAbortError")
        self.assertIn("function isAbortError(", source)
        self.assertIn("channel-switch", source)
        self.assertNotIn("function cancelListRequests(", source)

    def test_extracts_named_helpers_regardless_of_neighbor_order(self) -> None:
        html = read_index_html()
        helpers = extract_index_js(html, "playHls", "loadMore", "postClientLogs")
        self.assertIn("async function playHls(", helpers)
        self.assertIn("async function loadMore(", helpers)
        self.assertIn("function postClientLogs(", helpers)
        self.assertNotIn("function stopConvertPoll(", helpers)
        self.assertNotIn("function syncLanShareUi(", helpers)
        self.assertNotIn("function flushClientLogs(", helpers)


if __name__ == "__main__":
    unittest.main()
