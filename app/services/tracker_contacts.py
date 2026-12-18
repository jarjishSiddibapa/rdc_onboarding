"""
Seed data for the plant contact table (Admin -> Trackers -> Plant contacts): plant -> (Business Head, plant manager e-mail).

It is only a FALLBACK: the Business Head the hiring app derives from its own region mapping (Business Head <-> region
<-> plant) wins, and an admin can correct any row on the Plant contacts page. Keys are matched ignoring case, spaces
and hyphens.

The real list holds named people and their e-mail addresses, so it is NOT kept in git. Put it in
``app/services/plant_contacts.local.json`` (ignored by git) as ``{"Plant name": ["Business Head", "manager@example.com"]}``.
Without that file the fictional sample below is used, so a fresh clone still runs and the tests do not need real data.
"""
import json
from pathlib import Path

_SAMPLE = {
    'Sample Plant A': ('Asha Business Head', 'plant.a@example.com'),
    'Sample Plant B': ('Asha Business Head', ''),
    'Sample Plant C': ('Ravi Business Head', 'plant.c@example.com'),
}


def _load():
    path = Path(__file__).with_name('plant_contacts.local.json')
    if not path.is_file():
        return dict(_SAMPLE)
    with path.open(encoding='utf-8') as fh:
        return {plant: (head, email) for plant, (head, email) in json.load(fh).items()}


PLANT_CONTACTS = _load()
