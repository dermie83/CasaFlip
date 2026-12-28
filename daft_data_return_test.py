from daftlistings import Daft, Location, PropertyType, SearchType


def test_daft():
    daft = Daft()
    daft.set_location(Location.DUBLIN)
    daft.set_search_type(SearchType.RESIDENTIAL_SALE)
    daft.set_property_type(PropertyType.HOUSE)
    results = daft.search(max_pages=1)
    print(f"Fetched {len(results)} listings")

if __name__ == "__main__":
    test_daft()