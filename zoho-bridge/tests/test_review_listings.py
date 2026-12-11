# ISS-830: every Google listing in the reviews report, typed from the Master ORM
# Store List even when Google's name differs, renamed or duplicated.
import review_listings as rl

STORES = [
    {"id": "bhilai", "name": "Durian Furniture - Bhilai - Supela", "card_name": "Furniture - Bhilai - Supela",
     "city": "Bhilai", "location": "Supela", "pincode": "490023", "primary_vertical": "furniture",
     "store_type": "fofo"},
    {"id": "bharuch", "name": "Durian Furniture - Bharuch", "card_name": "Furniture - Bharuch",
     "city": "Bharuch", "location": "Bharuch", "pincode": "392001", "primary_vertical": "furniture",
     "store_type": "dealer"},
    {"id": "gurgaon", "name": "Durian Furniture - Gurgaon JMD", "card_name": "Furniture - Gurgaon JMD",
     "city": "Gurugram", "location": "JMD", "pincode": "110015", "primary_vertical": "furniture",
     "store_type": "coco"},
    {"id": "kirti-fhc", "name": "Durian Full Home Customisation - Delhi - Kirti Nagar",
     "card_name": "Full Home Customisation - Delhi - Kirti Nagar", "city": "Delhi", "location": "Kirti Nagar",
     "pincode": "110015", "primary_vertical": "fhc", "store_type": "coco"},
]


def test_short_name():
    assert rl.short_name("Durian Furniture - Bengaluru - Banaswadi") == "Bengaluru - Banaswadi"
    assert rl.short_name("Permanently Closed - Durian Furniture - Imphal") == "Imphal"
    assert rl.short_name("Durian Full Home Customisation - Delhi - Kirti Nagar") == "Delhi - Kirti Nagar"


def test_listings_match_stores_despite_different_names(monkeypatch):
    monkeypatch.setattr(rl, "_overrides", lambda: {})
    listings = [
        {"location_id": "1", "title": "Durian Furniture - Bhilai - Radhika Nagar", "pincode": "490023"},
        {"location_id": "2", "title": "Durian Furniture - Bharuch - Bholav", "pincode": ""},
        {"location_id": "3", "title": "Durian Furniture - Delhi - Gurgaon JMD", "pincode": "122002"},
        {"location_id": "4", "title": "Durian Full Home Customisation - Delhi - Kirti Nagar", "pincode": "110015"},
        {"location_id": "5", "title": "Durian Furniture - Meerut", "pincode": "250001"},
        {"location_id": "6", "title": "Durian Furniture - Bharuch", "pincode": ""},     # a 2nd listing
    ]
    got = rl.assign(listings, STORES)
    assert got["1"]["store_type"] == "FOFO" and got["1"]["store_name"] == "Bhilai - Radhika Nagar"
    assert got["2"]["store_type"] == "Dealer" or got["6"]["store_type"] == "Dealer"
    assert {got["2"]["store_type"], got["6"]["store_type"]} == {"Dealer", rl.NOT_IN_LIST}   # one store, one listing
    assert got["3"]["store_type"] == "COCO"                    # Gurgaon = Gurugram
    assert got["4"] == {"vertical": "fhc", "store_type": "COCO", "store_name": "Delhi - Kirti Nagar",
                        "store_id": "kirti-fhc"}
    assert got["5"]["store_type"] == rl.NOT_IN_LIST and got["5"]["vertical"] == "furniture"


def test_overrides_win(monkeypatch):
    monkeypatch.setattr(rl, "_overrides", lambda: {"5": {"type": "Dealer", "name": "Meerut"}, "9": "bhilai"})
    got = rl.assign([{"location_id": "5", "title": "Durian Furniture - Meerut"},
                     {"location_id": "9", "title": "Durian Furniture - Somewhere Else"}], STORES)
    assert got["5"]["store_type"] == "Dealer" and got["9"]["store_id"] == "bhilai"
