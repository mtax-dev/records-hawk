"""Prefill the Pennsylvania Office of Open Records' editable standard form."""

from hashlib import sha256
from io import BytesIO
from textwrap import wrap

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject

STANDARD_FORM = "https://www.openrecords.pa.gov/Documents/RTKL/RTKRequestForm.pdf"
STANDARD_FORM_SHA256 = "2a2684612a3511f112d9d4f75cbdd265cbe1cf27df1890a8ce3007d95fb6a322"


def prefill_standard_form(
    template: bytes,
    *,
    agency: str,
    requester: str,
    email: str,
    description: str,
    fee_limit: str = "",
    electronic: bool = True,
) -> bytes:
    """Return an editable form. The requester completes declarations and contact details."""
    if sha256(template).hexdigest() != STANDARD_FORM_SHA256:
        raise ValueError("This PDF differs from the verified Pennsylvania standard form. Fill it manually.")
    lines = [
        line
        for paragraph in description.strip().splitlines()
        for line in (wrap(paragraph, width=49) or [""])
    ]
    if len(lines) > 29:
        lines = ["See the attached request letter for the full", "records description and date range."]
    values = {
        "SUBMITTED TO AGENCY NAME": (agency, "/Helv", 9),
        "Full Name": (requester, "/Helv", 10),
        "Email_3": (email, "/Helv", 10),
        "Records Requested1": ("\n".join(lines[:9]), "/Helv", 10),
        "Records Requested2": ("\n".join(lines[9:]), "/Helv", 10),
    }
    if electronic:
        values.update({"Email_2": "/On", "Email_4": "/On", "Yes electronic": "/On"})
    if fee_limit:
        values.update({
            "I understand that my request may incur fees Notify me before further processing if fees will": "/On",
            "undefined": (fee_limit, "/Helv", 8),
        })

    source = PdfReader(BytesIO(template))
    writer = PdfWriter(clone_from=source)
    writer.root_object["/AcroForm"].get_object().pop(NameObject("/NeedAppearances"), None)
    writer.update_page_form_field_values(None, values, auto_regenerate=False)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
