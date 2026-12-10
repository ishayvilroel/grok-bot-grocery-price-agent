import socket

import pytest

from ilgp.gtin import check_digit_ok, gtin14, gtin_forms, is_gtin_shaped, same_gtin
from ilgp.sanitize import clean_payload, clean_tag, clean_tags, clean_text, strip_html


@pytest.mark.parametrize(
    "code",
    [
        "7290004131074",
        "7290108504293",
        "7290000000107",
        "7290000000114",
        "7290000000121",
        "7290000000138",
        "7290000000145",
        "7290000000152",
        "12345670",
        "12345678901231",
        "036000291452",
    ],
)
def test_check_digit_ok_true(code):
    assert check_digit_ok(code) is True


@pytest.mark.parametrize(
    "code",
    [
        "7290000000101",
        "7290000000001",
        "7290000000002",
        "12345678",
        "12345678901234",
        "123456789",
        "36000291452",
        "abc",
        "",
        "٧٢٩٠٠٠٤١٣١٠٧٤",
        None,
        7290004131074,
    ],
)
def test_check_digit_ok_false(code):
    assert check_digit_ok(code) is False


def test_is_gtin_shaped():
    assert is_gtin_shaped("12345678")
    assert not is_gtin_shaped("123456789")
    assert not is_gtin_shaped("٧٢٩٠٠٠٤١٣١٠٧٤")
    assert not is_gtin_shaped(None)


def test_same_gtin():
    assert same_gtin("036000291452", "0036000291452") is True
    assert same_gtin("36000291452", "036000291452") is False
    assert same_gtin(None, "7290004131074") is False


def test_gtin14():
    assert gtin14("7290004131074") == "07290004131074"
    for bad in ["", "123456789012345", "12a", "٧"]:
        with pytest.raises(ValueError):
            gtin14(bad)


def test_gtin_forms():
    forms = gtin_forms("036000291452")
    assert {"036000291452", "36000291452", "0036000291452", "00036000291452"} <= forms
    assert "7290004131074" in gtin_forms("07290004131074")


def test_gtin_forms_all_zero_has_no_empty_form():
    assert "" not in gtin_forms("0000")


def test_clean_text_strips_control_bidi_and_script():
    raw = "חלב‮⁦ <script>x</script>\x1b[31m אדום\x00​\n\tמלח"
    assert clean_text(raw) == "חלב [31m אדום מלח"


def test_clean_text_no_length_bound_on_tags():
    assert clean_text("<b>" + "a" * 500 + "</b>") == "a" * 500


def test_clean_text_keeps_entities_and_bare_lt():
    assert clean_text("&lt;b&gt; 5 < 6") == "&lt;b&gt; 5 < 6"


def test_clean_text_max_len_and_empty():
    assert clean_text("a" * 50, max_len=10) == "a" * 9 + "…"
    assert clean_text("  ") is None
    assert clean_text(5) is None


def test_strip_html_plain_passthrough():
    assert strip_html("a < b") == "a < b"


def test_clean_tag():
    assert clean_tag("en:Milk") == "milk"
    assert clean_tag("he:שומשום") == "he:שומשום"
    assert clean_tag(5) is None


def test_clean_tags():
    value = ["en:milk", "en:Milk", 5, "", "he:שומשום", "en:‮milk"]
    assert clean_tags(value) == ["milk", "he:שומשום"]
    assert clean_tags("en:milk") is None
    assert clean_tags([]) == []


def test_clean_payload():
    obj = {"a": ["x‮y", {"b": "\x1b"}], "n": 1}
    assert clean_payload(obj) == {"a": ["xy", {"b": ""}], "n": 1}


def test_network_guard_blocks_sockets():
    with pytest.raises(RuntimeError, match="network disabled"):
        socket.create_connection(("example.com", 80))


def test_controls_cannot_reassemble_markup():
    assert clean_text("<\u202escript>hidden</script>מלח") == "מלח"
