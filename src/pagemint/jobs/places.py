"""Place names, so a search for a country also finds jobs listed only by city or state.

Job boards often write just "Bangalore" or "Austin, TX". Without this list a search for
"India" or "United States" would miss those jobs. The lists cover the main cities and
states/regions where tech, media and business jobs are posted; they are not complete.
"""

from __future__ import annotations

import re

# Spellings of the same city or country. A search for one also matches the others.
ALIASES: list[set[str]] = [
    {"bengaluru", "bangalore"},
    {"gurugram", "gurgaon"},
    {"mumbai", "bombay"},
    {"chennai", "madras"},
    {"kolkata", "calcutta"},
    {"thiruvananthapuram", "trivandrum"},
    {"kochi", "cochin"},
    {"mysuru", "mysore"},
    {"mangaluru", "mangalore"},
    {"puducherry", "pondicherry"},
    {"visakhapatnam", "vizag"},
    {"vadodara", "baroda"},
    {"kozhikode", "calicut"},
    {"pune", "poona"},
    {"delhi", "new delhi", "delhi ncr", "ncr"},
    {"new york", "nyc", "new york city"},
    {"san francisco", "sf", "bay area", "san francisco bay area"},
    {"united kingdom", "uk", "great britain", "england", "gbr"},
    {"united states", "us", "usa", "u.s.", "u.s.a.", "united states of america", "america"},
    {"united arab emirates", "uae"},
    {"netherlands", "the netherlands", "holland", "nld"},
    {"germany", "deutschland", "deu"},
    {"india", "ind"},
    {"south korea", "korea"},
]

# Country -> places inside it (cities, states, regions).
COUNTRY_PLACES: dict[str, set[str]] = {
    "india": {
        "bengaluru", "bangalore", "chennai", "madras", "hyderabad", "secunderabad", "mumbai", "bombay",
        "navi mumbai", "thane", "pune", "delhi", "new delhi", "ncr", "gurugram", "gurgaon", "noida",
        "greater noida", "ghaziabad", "faridabad", "kolkata", "calcutta", "coimbatore", "ahmedabad",
        "gandhinagar", "jaipur", "kochi", "cochin", "thiruvananthapuram", "trivandrum", "chandigarh",
        "mohali", "indore", "bhopal", "nagpur", "lucknow", "kanpur", "mysuru", "mysore", "mangaluru",
        "mangalore", "madurai", "tiruchirappalli", "trichy", "salem", "vellore", "hosur", "visakhapatnam",
        "vizag", "vijayawada", "bhubaneswar", "surat", "vadodara", "baroda", "goa", "panaji", "patna",
        "ranchi", "dehradun", "kozhikode", "calicut", "puducherry", "pondicherry", "nashik", "aurangabad",
        "karnataka", "tamil nadu", "telangana", "maharashtra", "haryana", "uttar pradesh", "west bengal",
        "kerala", "gujarat", "rajasthan", "andhra pradesh", "odisha", "madhya pradesh", "punjab", "bihar",
        "jharkhand", "uttarakhand", "assam",
    },
    "united states": {
        "new york", "nyc", "san francisco", "bay area", "los angeles", "seattle", "boston", "austin",
        "chicago", "denver", "atlanta", "dallas", "houston", "miami", "san jose", "san diego", "san mateo",
        "palo alto", "mountain view", "sunnyvale", "menlo park", "redwood city", "oakland", "portland",
        "philadelphia", "pittsburgh", "washington dc", "washington, dc", "washington d.c.", "phoenix",
        "salt lake city", "minneapolis", "detroit", "nashville", "raleigh", "charlotte", "columbus",
        "st. louis", "kansas city", "baltimore", "tampa", "orlando", "las vegas", "sacramento", "irvine",
        "boulder", "cambridge, ma", "jersey city", "brooklyn", "manhattan",
        "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
        "florida", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
        "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
        "nevada", "new hampshire", "new jersey", "new mexico", "north carolina", "north dakota", "ohio",
        "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee",
        "texas", "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    },
    "united kingdom": {
        "london", "manchester", "edinburgh", "glasgow", "birmingham", "bristol", "leeds", "cambridge", "oxford",
        "belfast", "cardiff", "liverpool", "newcastle", "nottingham", "sheffield", "reading", "brighton",
        "scotland", "wales", "northern ireland",
    },
    "canada": {
        "toronto", "vancouver", "montreal", "montréal", "ottawa", "calgary", "edmonton", "waterloo", "kitchener",
        "winnipeg", "halifax", "quebec", "québec", "ontario", "british columbia", "alberta", "manitoba",
        "nova scotia", "saskatchewan",
    },
    "germany": {"berlin", "munich", "münchen", "hamburg", "frankfurt", "cologne", "köln", "stuttgart",
                "düsseldorf", "dusseldorf", "leipzig", "dresden", "nuremberg", "nürnberg", "bavaria", "bayern"},
    "france": {"paris", "lyon", "marseille", "toulouse", "lille", "bordeaux", "nantes", "nice"},
    "netherlands": {"amsterdam", "rotterdam", "the hague", "utrecht", "eindhoven"},
    "ireland": {"dublin", "cork", "galway", "limerick"},
    "spain": {"madrid", "barcelona", "valencia", "seville", "malaga", "málaga"},
    "portugal": {"lisbon", "porto"},
    "italy": {"milan", "milano", "rome", "roma", "turin", "torino"},
    "poland": {"warsaw", "kraków", "krakow", "wrocław", "wroclaw", "gdańsk", "gdansk", "poznań", "poznan"},
    "sweden": {"stockholm", "gothenburg", "malmö", "malmo"},
    "switzerland": {"zurich", "zürich", "geneva", "basel", "lausanne"},
    "australia": {"sydney", "melbourne", "brisbane", "perth", "adelaide", "canberra", "new south wales", "nsw",
                  "victoria", "queensland"},
    "singapore": {"singapore"},
    "united arab emirates": {"dubai", "abu dhabi", "sharjah"},
    "japan": {"tokyo", "osaka", "kyoto", "yokohama"},
    "brazil": {"são paulo", "sao paulo", "rio de janeiro", "belo horizonte", "curitiba"},
    "mexico": {"mexico city", "ciudad de méxico", "guadalajara", "monterrey"},
    "philippines": {"manila", "makati", "taguig", "cebu", "quezon city"},
    "israel": {"tel aviv", "jerusalem", "haifa", "herzliya"},
}

US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}
# "Austin, TX" / "Boston, MA 02110" / "Remote - CA". Upper case only, so "in" or "or" in text do not count.
_US_CODE_RE = re.compile(r"(?:,|\s-)\s*(" + "|".join(sorted(US_STATE_CODES)) + r")\b(?![a-z])")

_ALIAS_OF: dict[str, set[str]] = {}
for _group in ALIASES:
    for _name in _group:
        _ALIAS_OF[_name] = _group


def aliases(name: str) -> set[str]:
    name = name.strip().lower()
    return set(_ALIAS_OF.get(name, {name}))


def country_of(name: str) -> str | None:
    """The COUNTRY_PLACES key when ``name`` names a country (any spelling), else None."""
    for variant in aliases(name):
        if variant in COUNTRY_PLACES:
            return variant
    return None


def word_in(variant: str, haystack: str) -> bool:
    """``variant`` appears in ``haystack`` as whole words ("india" is not in "indiana")."""
    return re.search(rf"(?<![\w]){re.escape(variant)}(?![\w])", haystack) is not None


def _other_country_named(haystack: str, country: str) -> bool:
    for other, places in COUNTRY_PLACES.items():
        if other == country:
            continue
        if any(word_in(v, haystack) for v in aliases(other)) or any(word_in(p, haystack) for p in places):
            return True
    return False


def in_country(country: str, original: str) -> bool:
    """Whether a job location string (as written by the board) lies in ``country``."""
    haystack = original.lower()
    if any(word_in(p, haystack) for p in COUNTRY_PLACES[country]):
        # A city name shared with another country ("Cambridge", "Victoria") only counts when no
        # other country is named.
        return not _other_country_named(haystack, country) or any(word_in(v, haystack) for v in aliases(country))
    if country == "united states" and _US_CODE_RE.search(original):
        return not _other_country_named(haystack, country)
    return False
