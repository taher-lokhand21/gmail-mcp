import time

import pytest

from gmail_mcp.mail import _to_html, html_to_text


@pytest.mark.parametrize(
    ("source", "text"),
    [
        ("<p>One</p><p>Two</p>", "One\n\nTwo"),
        ("<div>a</div><div><br></div><div>b</div>", "a\n\nb"),
        ("a<br>b<br/>c", "a\nb\nc"),
        ("  lots \n of   <b> space </b> here ", "lots of space here"),
        ("fish &amp; chips&nbsp;&lt;3 caf&eacute;", "fish & chips\xa0<3 café"),
        ('<a href="https://x.invalid/a?b=1&amp;c=2">the page</a>.', "the page (https://x.invalid/a?b=1&c=2)."),
        ('<a href="https://x.invalid/">https://x.invalid</a>', "https://x.invalid"),
        ('<a href="mailto:a@example.invalid">a@example.invalid</a>', "a@example.invalid"),
        ('<a href="https://evil.invalid">https://bank.invalid</a>', "https://bank.invalid (https://evil.invalid)"),
        ('<a href="javascript:x()">go</a> <a href="#top">up</a> <a>no</a>', "go up no"),
        ('<a href="https://x.invalid"><img src="b.png" alt="Pay now"></a>', "Pay now (https://x.invalid)"),
        ('<a href="https://x.invalid"><img src="b.png"></a>', ""),
        ("<ul><li>a<li>b<ul><li>c</ul></ul>d", "- a\n- b\n  - c\n\nd"),
        ("<ol><li><p>a</p></li><li>b</li></ol>", "1. a\n\n2. b"),
        ("<table><tr><td>a</td><th>b</th></tr><tr><td><p>c</p><td><p>d</p></table>", "a | b\nc | d"),
        ("<table><tr><td></td><td>only</td></tr></table>", "only"),
        ("<pre>a\n  b</pre>c", "a\n  b\n\nc"),
        ("<title>t</title><style>p{x}</style><script>alert('<p>')</script><!-- c -->body", "body"),
        ("<h1>Big</h1>text", "Big\n\ntext"),
        ("<p>open <b>tags", "open tags"),
        ("</div></p>stray", "stray"),
        ("", ""),
    ],
)
def test_html_to_text(source, text):
    assert html_to_text(source) == text


@pytest.mark.parametrize(
    "hidden",
    [
        'style="display:none"',
        'style="DISPLAY: None !important; color:red"',
        'style="color:#fff; visibility : hidden"',
        'style="opacity:0"',
        'style="max-height:0px; overflow:hidden"',
        "hidden",
    ],
)
def test_hidden_text_is_dropped(hidden):
    assert html_to_text(f"<div {hidden}>secret <p>more<br>x</p><td>y</div>shown") == "shown"
    assert html_to_text(f"<p {hidden}>secret<p>shown") == "shown"


@pytest.mark.parametrize("style", ["opacity:0.9", "font-size:0", "max-height:0", "line-height:0", "display:block"])
def test_visible_text_is_kept(style):
    assert html_to_text(f'<div style="{style}">shown</div>') == "shown"


def test_our_own_html_reads_back_as_the_same_words():
    text = 'Hi <Ana> & "Bo",\n\n  see https://x.invalid/a_(b)?c=1&d=2, or (https://y.invalid).\n\n\n> quoted'
    made = _to_html(text)
    assert '<a href="https://x.invalid/a_(b)?c=1&amp;d=2">' in made
    assert '(<a href="https://y.invalid">https://y.invalid</a>).' in made
    assert "&lt;Ana&gt;" in made and "<Ana>" not in made
    assert html_to_text(made).split() == text.split()


def test_a_link_cannot_break_out_of_its_attribute():
    assert "<img" not in _to_html('https://x.invalid/"><img src=x>')


@pytest.mark.parametrize(
    "piece", ["<div>x", "</b>", "<a href=https://x.invalid>y", "<ul><li>", "<td>", "&", "<p hidden>", " "]
)
def test_hostile_html_finishes_quickly(piece):
    start = time.monotonic()
    html_to_text(piece * 40_000)
    assert time.monotonic() - start < 5
