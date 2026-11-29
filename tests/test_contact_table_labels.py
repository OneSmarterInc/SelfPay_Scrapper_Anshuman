from clearprice.extraction.contact_values import PHONE_FIELD, identity
from clearprice.extraction.contacts import extract_contacts


def phones(html):
    contacts, _ = extract_contacts(html, "https://provider.example/contact")
    return {identity(PHONE_FIELD, row["value"]) for row in contacts if row["kind"] == "phone"}


def test_fax_label_in_neighboring_table_cell_is_not_a_call_number():
    html = "<table><tr><td>Telephone</td><td>(512) 501-3840</td></tr><tr><td>Fax</td><td>(512) 501-3841</td></tr></table>"
    assert phones(html) == {identity(PHONE_FIELD, "512-501-3840")}


def test_phone_and_fax_inside_one_table_cell_keep_the_call_number():
    html = (
        "<table><tr><td>Contact</td><td>Phone: (775) 507-3331 Fax: (775) 540-0014</td></tr></table>"
    )
    assert phones(html) == {identity(PHONE_FIELD, "775-507-3331")}
