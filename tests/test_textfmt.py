import unittest

from gub.textfmt import (bbcode_images, bbcode_to_md, clean_title, excerpt, first_sentences, html_to_md, plain,
                         safe, tidy)


class BBCodeTests(unittest.TestCase):
    def test_headings_bold_and_lists(self):
        src = "[h1]Patch 1.2[/h1]\n[p]Hello [b]world[/b][/p]\n[list]\n[*]One\n[*] Two [i]italic[/i]\n[/list]"
        md = bbcode_to_md(src)
        self.assertIn("**Patch 1.2**", md)
        self.assertIn("Hello **world**", md)
        self.assertIn("• One", md)
        self.assertIn("• Two *italic*", md)
        self.assertNotIn("[", md)

    def test_heading_with_inner_bold_has_no_quadruple_stars(self):
        md = bbcode_to_md("[h2][b]Gameplay[/b][/h2]text")
        self.assertIn("**Gameplay**", md)
        self.assertNotIn("****", md)

    def test_whitespace_moves_outside_emphasis(self):
        md = bbcode_to_md("a[b] bold [/b]b")
        self.assertIn("a **bold** b", md)

    def test_new_style_paragraph_list(self):
        src = "[list][*][p]First item[/p][/*][*][p]Second item[/p][/*][/list][p]After[/p]"
        md = bbcode_to_md(src)
        self.assertEqual(md.split("\n")[0], "• First item")
        self.assertEqual(md.split("\n")[1], "• Second item")
        self.assertTrue(md.endswith("After"))

    def test_nested_and_ordered_lists(self):
        src = "[olist][*]A[list][*]A1[*]A2[/list][*]B[/olist]"
        md = bbcode_to_md(src)
        self.assertIn("1. A", md)
        self.assertIn("  • A1", md)
        self.assertIn("2. B", md)

    def test_links_dropped_or_kept(self):
        src = "See [url=https://example.com/x]the notes[/url] now"
        self.assertEqual(bbcode_to_md(src), "See the notes now")
        self.assertEqual(bbcode_to_md(src, keep_links=True), "See [the notes](https://example.com/x) now")

    def test_images_and_media_are_removed_but_text_survives(self):
        src = ("Intro [img]{STEAM_CLAN_IMAGE}/123/abc.png[/img] middle "
               "[img src=\"{STEAM_CLAN_IMAGE}/123/def.jpg\"][/img]"
               "[previewyoutube=dQw4w9WgXcQ;full][/previewyoutube] [video mp4=\"x\" poster=\"y\"] end")
        md = bbcode_to_md(src)
        self.assertEqual(md, "Intro\nmiddle\nend")
        self.assertEqual(bbcode_images(src), [
            "https://clan.akamai.steamstatic.com/images/123/abc.png",
            "https://clan.akamai.steamstatic.com/images/123/def.jpg",
        ])

    def test_unclosed_media_tag_does_not_swallow_the_rest(self):
        md = bbcode_to_md("[previewyoutube=abc;full]\nThe real notes are here.")
        self.assertIn("The real notes are here.", md)

    def test_unknown_brackets_stay_literal(self):
        md = bbcode_to_md("[NA] servers and [EU] servers, escaped \\[b\\]")
        self.assertIn("[NA] servers", md)
        self.assertIn("[EU] servers", md)
        self.assertIn("[b]", md)

    def test_table_rows(self):
        md = bbcode_to_md("[table][tr][th]Gun[/th][th]Dmg[/th][/tr][tr][td]AK[/td][td]36[/td][/tr][/table]")
        self.assertIn("Gun | Dmg", md)
        self.assertIn("AK | 36", md)

    def test_pings_are_neutralised(self):
        md = bbcode_to_md("hello @everyone and <@&123456> and @here")
        self.assertNotIn("@everyone", md)
        self.assertNotIn("@here", md)
        self.assertNotIn("<@&1", md)


class HtmlTests(unittest.TestCase):
    def test_basic_structure(self):
        src = "<h2>Balance</h2><p>Hello <strong>world</strong> &amp; co.</p><ul><li>One</li><li>Two <em>x</em></li></ul>"
        md, images = html_to_md(src)
        self.assertIn("**Balance**", md)
        self.assertIn("Hello **world** & co.", md)
        self.assertIn("• One", md)
        self.assertIn("• Two *x*", md)
        self.assertEqual(images, [])

    def test_scripts_and_styles_are_dropped(self):
        md, _ = html_to_md("<p>Keep</p><script>alert(1)</script><style>p{}</style><p>this</p>")
        self.assertEqual(md, "Keep\n\nthis")

    def test_images_and_links(self):
        src = '<p><img src="/img/a.png"> <a href="/news/1">Read more</a></p>'
        md, images = html_to_md(src, keep_links=True, base_url="https://example.com/x/")
        self.assertEqual(images, ["https://example.com/img/a.png"])
        self.assertIn("[Read more](https://example.com/news/1)", md)

    def test_broken_markup_does_not_raise(self):
        md, _ = html_to_md("<p>Unclosed <b>bold <ul><li>item")
        self.assertIn("Unclosed", md)
        self.assertIn("item", md)

    def test_consecutive_bold_headings_stay_on_their_own_lines(self):
        src = ('<h2><strong>Hotfixes</strong></h2>\r\n<hr />\r\n<p><strong><span>December 4, 2026</span></strong></p>'
               '\r\n<p><strong>Housing</strong></p><ul><li>Fix</li></ul>')
        md, _ = html_to_md(src)
        self.assertEqual(md, "**Hotfixes**\n\n**December 4, 2026**\n\n**Housing**\n\n• Fix")

    def test_whitespace_is_collapsed(self):
        md, _ = html_to_md("<p>one\n   two\t three</p>")
        self.assertEqual(md, "one two three")


class ExcerptTests(unittest.TestCase):
    def test_short_text_is_untouched(self):
        self.assertEqual(excerpt("hello\nworld", 100), "hello\nworld")

    def test_cut_on_line_boundary_with_ellipsis(self):
        text = "\n".join(f"• line number {i}" for i in range(50))
        out = excerpt(text, 120)
        self.assertLessEqual(len(out), 123)
        self.assertTrue(out.endswith("…"))
        for line in out.split("\n")[:-1]:
            self.assertRegex(line, r"^• line number \d+$")

    def test_trailing_heading_is_dropped(self):
        text = "Intro text here that is fairly long.\n\n**Heading**\n" + "x" * 500
        out = excerpt(text, 60)
        self.assertNotIn("**Heading**", out)

    def test_markdown_is_balanced_after_cut(self):
        text = "Start **" + "bold words " * 40 + "** end"
        out = excerpt(text, 100)
        self.assertEqual(out.count("**") % 2, 0)

    def test_half_link_is_repaired(self):
        text = "Read [the full patch notes](https://example.com/" + "a" * 300 + ") today"
        out = excerpt(text, 80)
        self.assertNotIn("](", out)

    def test_zero_limit(self):
        self.assertEqual(excerpt("abc", 0), "")

    def test_first_sentences(self):
        self.assertEqual(first_sentences("One. Two. Three.", 100), "One. Two. Three.")
        self.assertTrue(first_sentences("word " * 100, 40).endswith("…"))


class MiscTests(unittest.TestCase):
    def test_clean_title(self):
        self.assertEqual(clean_title("  Patch&nbsp;1.2 <b>out</b>\n now "), "Patch 1.2 out now")
        self.assertLessEqual(len(clean_title("x" * 500)), 256)

    def test_safe(self):
        self.assertNotIn("@everyone", safe("@everyone"))
        self.assertEqual(safe("plain text"), "plain text")

    def test_plain(self):
        self.assertEqual(plain("**a** [b](http://x) `c`"), "a b c")

    def test_tidy_drops_empty_bullets_and_extra_blank_lines(self):
        self.assertEqual(tidy("a\n\n\n\n• \n•  b  \n"), "a\n\n• b")


if __name__ == "__main__":
    unittest.main()
