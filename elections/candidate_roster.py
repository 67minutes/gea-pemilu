"""Committee-supplied candidate identities and unmodified portrait assets."""

# Dzaki Fachri Rusadhi (12024001) withdrew; his portrait stays on disk but is no longer shown.
PORTRAITS = {nim: f"img/candidates/{nim}.jpeg" for nim in ("12024017", "12024071")}

ROSTER = [
    {"slug": "kahim", "number": 1, "name": "Rafael Putra Adventus Naibaho", "nim": "12024017"},
    {"slug": "kahim", "number": 2, "name": "Kotak kosong", "nim": "", "is_blank": True,
     "profile_id": "Pilih kotak kosong jika tidak memilih calon Ketua Umum BPH.",
     "profile_en": "Choose the empty box if you do not choose the Ketua Umum BPH candidate."},
    {"slug": "senator", "number": 1, "name": "Juni Martha Octavia", "nim": "12024071"},
    {"slug": "senator", "number": 2, "name": "Kotak kosong", "nim": "", "is_blank": True,
     "profile_id": "Pilih kotak kosong jika tidak memilih calon senator.",
     "profile_en": "Choose the empty box if you do not choose the senator candidate."},
]
