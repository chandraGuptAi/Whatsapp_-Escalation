"""Sender identity: verified only by the name pattern or directory; otherwise a likely role."""
from app.core.analysis.identity import decide_all


def person(author, name, staff=0, seller=0, phone=None):
    return dict(author=author, name=name, phone=phone, staff_votes=staff, seller_votes=seller)


def test_signs_and_likely_roles():
    rows = {p["author"]: p for p in decide_all([
        person("a", "ARAFAT KHAN-726-BIGSHIP", seller=9),          # pattern wins over behaviour
        person("b", "Ravi - 55 - Seller"),
        person("c", "SNEHA JAIN-576-BIGSHIP"), person("d", "Sneha Jain-576-BIGSHIP"),  # same ID, same name
        person("e", "Amit-900-BIGSHIP"), person("f", "Rohit-900-BIGSHIP"),           # same ID, two names
        person("g", "Graham BigShip HR"),                          # staff hint in name, not verified
        person("h", "+919876543210", staff=8, seller=1),           # behaviour says staff
        person("i", "Prabhat", staff=1, seller=5),                 # behaviour says seller
        person("j", "Rinika", staff=1, seller=1),                  # not enough evidence
    ])}
    assert (rows["a"]["sign"], rows["a"]["effective_role"], rows["a"]["label"]) == ("👤", "employee", "👤 ARAFAT KHAN")
    assert (rows["b"]["sign"], rows["b"]["effective_role"]) == ("🛒", "seller")
    assert rows["c"]["status"] == rows["d"]["status"] == "employee"
    assert rows["e"]["sign"] == rows["f"]["sign"] == "⚠️" and rows["e"]["label"] == "⚠️ Amit (likely staff)"
    assert (rows["g"]["sign"], rows["g"]["effective_role"], rows["g"]["label"]) == ("❓", "employee", "❓ Graham BigShip HR (likely staff)")
    assert rows["h"]["effective_role"] == "employee" and rows["h"]["verified_role"] is None
    assert rows["i"]["label"] == "❓ Prabhat (likely seller)"
    assert rows["j"]["effective_role"] is None and rows["j"]["label"] == "❓ Rinika"


def test_directory_overrides_pattern():
    rows = decide_all([person("a", "Ravi-1-BIGSHIP")], directory_check=lambda p: "seller")
    assert rows[0]["sign"] == "🛒" and rows[0]["effective_role"] == "seller"
