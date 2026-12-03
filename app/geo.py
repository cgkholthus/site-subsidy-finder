"""Site lookups against free public data: Census geocoder, HUD eGIS layers and city GIS layers."""

import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import cities

CENSUS_GEOCODER = "https://geocoding.geo.census.gov/geocoder/geographies/onelineaddress"
HUD_ARCGIS = "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services"

HUD_LAYERS = {
    "qct": "QUALIFIED_CENSUS_TRACTS_2026/FeatureServer/0",
    "dda": "Difficult_Development_Areas_2026/FeatureServer/0",
    "opportunity_zone": "Opportunity_Zones/FeatureServer/13",
    "promise_zone": "Promise_Zones/FeatureServer/14",
    "fmr": "Fair_Market_Rents/FeatureServer/0",
}
LIHTC_LAYER = "LIHTC/FeatureServer/0"

# Address autocomplete: each city's own official address data.
NOLA_ADDRESSES = "https://maps.nola.gov/server/rest/services/Addresses/Site_Address_Point/MapServer/0/query"
PDX_SUGGEST = "https://www.portlandmaps.com/arcgis/rest/services/Public/Address_Geocoding_PDX/GeocodeServer/suggest"
# Official address points for the newer cities: Utah's statewide file (UGRC), San Diego's city address points,
# Seattle's Master Address File and Nebraska's statewide file (NG911 address points).
UT_ADDRESSES = "https://services1.arcgis.com/99lidPhWCzftIe9K/arcgis/rest/services/UtahAddressPoints/FeatureServer/0/query"
SD_ADDRESSES = "https://webmaps.sandiego.gov/arcgis/rest/services/GeocoderMerged/MapServer/2/query"
SEA_ADDRESSES = "https://services.arcgis.com/ZOyb2t4B0UYuYNYH/arcgis/rest/services/Active_Addresses_(MAF)NEW/FeatureServer/0/query"
NE_ADDRESSES = "https://gis.ne.gov/Enterprise/rest/services/Address_Points/FeatureServer/0/query"
MAX_SUGGESTIONS = 5
NEARBY_RADIUS_METERS = 1609  # one mile

# National Park Service's National Register points. Their locations are approximate (often +/- 12 m or more),
# so a listing only counts when its street address matches the site's address, not just because it's nearby.
NPS_NRHP_POINTS = "https://mapservices.nps.gov/arcgis/rest/services/cultural_resources/nrhp_locations/MapServer/0/query"
NRHP_SEARCH_METERS = 150
STREET_WORDS = {"SAINT": "ST", "STREET": "ST", "AVENUE": "AVE", "BOULEVARD": "BLVD", "DRIVE": "DR", "ROAD": "RD",
                "PLACE": "PL", "COURT": "CT", "PARKWAY": "PKWY", "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
                "NORTHWEST": "NW", "NORTHEAST": "NE", "SOUTHWEST": "SW", "SOUTHEAST": "SE"}
STREET_NOISE = {"ST", "AVE", "BLVD", "DR", "RD", "PL", "CT", "PKWY", "N", "S", "E", "W", "NW", "NE", "SW", "SE", "WAY", "LN", "HWY"}


class LookupError_(Exception):
    pass


def _get_json(url, params, timeout=30):
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": "affordable-housing-research/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def geocode(address):
    data = _get_json(CENSUS_GEOCODER, {
        "address": address,
        "benchmark": "Public_AR_Current",
        "vintage": "Current_Current",
        "format": "json",
    })
    matches = data.get("result", {}).get("addressMatches", [])
    if not matches:
        raise LookupError_("No match for that address. Try including street, city, state and ZIP.")
    m = matches[0]
    geos = m["geographies"]

    def first(layer):
        items = geos.get(layer) or []
        return items[0] if items else None

    state = first("States") or {}
    county = first("Counties") or {}
    tract = first("Census Tracts") or {}
    place = first("Incorporated Places")
    subdivision = first("County Subdivisions")
    urban = first("Urban Areas")
    district = first("120th Congressional Districts")
    return {
        "matched_address": m["matchedAddress"],
        "lon": m["coordinates"]["x"],
        "lat": m["coordinates"]["y"],
        "zip": m.get("addressComponents", {}).get("zip"),
        "state_name": state.get("NAME"),
        "state_abbr": state.get("STUSAB"),
        "state_fips": state.get("STATE"),
        "county_name": county.get("NAME"),
        "county_fips": county.get("COUNTY"),
        "tract_geoid": tract.get("GEOID"),
        "tract_name": tract.get("NAME"),
        "tract_code": tract.get("TRACT"),
        # Unincorporated sites have no place; fall back to the county subdivision (township etc).
        "city": (place or {}).get("NAME") or (subdivision or {}).get("NAME"),
        "place_geoid": (place or {}).get("GEOID"),
        "incorporated": place is not None,
        "urban_area": (urban or {}).get("NAME"),
        "congressional_district": (district or {}).get("NAME"),
    }


def _point_query(layer, lon, lat, extra=None):
    params = {
        "geometry": json.dumps({"x": lon, "y": lat, "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*",
        "returnGeometry": "false",
        "f": "json",
    }
    params.update(extra or {})
    data = _get_json(f"{HUD_ARCGIS}/{layer}/query", params)
    if "error" in data:
        raise LookupError_(data["error"].get("message", "HUD query failed"))
    return [f["attributes"] for f in data.get("features", [])]


def _district_names(layer, lon, lat):
    """Names of the city district features (TIF, historic, zoning overlay...) that contain the point.

    Optional layer settings: "where" filters features (e.g. only historic overlays), "buffer_m" also counts
    features within that many meters (for parcel-based layers, since the geocoded point often sits in the
    street), and "constant" names every match the same (for layers whose features have no name field).
    """
    field = layer.get("field") or "OBJECTID"
    params = {
        "geometry": json.dumps({"x": lon, "y": lat, "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": field,
        "returnGeometry": "false",
        "f": "json",
    }
    if layer.get("where"):
        params["where"] = layer["where"]
    if layer.get("buffer_m"):
        params.update({"distance": layer["buffer_m"], "units": "esriSRUnit_Meter"})
    data = _get_json(f"{layer['url']}/query", params)
    if "error" in data:
        raise LookupError_(data["error"].get("message", "City map query failed"))
    features = data.get("features", [])
    if layer.get("constant"):
        return [layer["constant"]] if features else []
    names = [str(f["attributes"].get(field) or "").strip() for f in features]
    return sorted({n for n in names if n})


def _street_key(text):
    """Distinctive words of a street name, e.g. "St. Charles Ave." -> ("CHARLES",), "SW 3RD AVE" -> ("3RD",)."""
    words = [STREET_WORDS.get(w, w) for w in re.sub(r"[^A-Z0-9 ]", " ", text.upper()).split()]
    return tuple(w for w in words if w not in STREET_NOISE)


def _split_address(text):
    """("920, 924-928 SW 3rd Ave.") -> ({920, 924, 925, 926, 927, 928}, street key)."""
    m = re.match(r"^\s*([\d\s,&\-–and]+?)\s+([A-Za-z].*)$", text or "")
    if not m:
        return set(), ()
    numbers = set()
    for part in re.split(r"[,&]|\band\b", m.group(1)):
        bounds = [int(n) for n in re.findall(r"\d+", part)]
        if len(bounds) == 2 and 0 <= bounds[1] - bounds[0] <= 200:
            numbers.update(range(bounds[0], bounds[1] + 1))
        else:
            numbers.update(bounds)
    return numbers, _street_key(m.group(2))


def _nrhp_listings(site):
    """National Register listings whose address matches the site (individually listed buildings and structures)."""
    number, street = _split_address(site["matched_address"].split(",")[0])
    if not number or not street:
        return []
    data = _get_json(NPS_NRHP_POINTS, {
        "geometry": json.dumps({"x": site["lon"], "y": site["lat"], "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "distance": NRHP_SEARCH_METERS,
        "units": "esriSRUnit_Meter",
        "outFields": "RESNAME,ResType,Address,NRIS_Refnum,CertDate,Is_NHL,NARA_URL,STATUS",
        "returnGeometry": "false",
        "f": "json",
    }, timeout=15)
    if "error" in data:
        raise LookupError_(data["error"].get("message", "National Register query failed"))
    found = []
    for f in data.get("features", []):
        a = f["attributes"]
        if (a.get("ResType") or "").lower() == "district" or (a.get("STATUS") or "Listed") != "Listed":
            continue
        numbers, key = _split_address(a.get("Address") or "")
        if number & numbers and key == street:
            found.append({
                "name": a.get("RESNAME"),
                "reference_number": a.get("NRIS_Refnum"),
                "listed": (a.get("CertDate") or "")[:4] or None,
                "national_historic_landmark": (a.get("Is_NHL") or "").strip().upper() == "X",
                "record_url": a.get("NARA_URL"),
            })
    return found


def _nearby_lihtc(lon, lat):
    params = {
        "geometry": json.dumps({"x": lon, "y": lat, "spatialReference": {"wkid": 4326}}),
        "geometryType": "esriGeometryPoint",
        "inSR": 4326,
        "spatialRel": "esriSpatialRelIntersects",
        "distance": NEARBY_RADIUS_METERS,
        "units": "esriSRUnit_Meter",
        "outFields": "PROJECT,PROJ_ADD,PROJ_CTY,N_UNITS,LI_UNITS,YR_PIS,BOND,HOME,CDBG,NON_PROF",
        "returnGeometry": "true",
        "outSR": 4326,
        "resultRecordCount": 200,
        "f": "json",
    }
    data = _get_json(f"{HUD_ARCGIS}/{LIHTC_LAYER}/query", params)
    if "error" in data:
        raise LookupError_(data["error"].get("message", "HUD query failed"))
    out = []
    for f in data.get("features", []):
        a = f["attributes"]
        g = f.get("geometry") or {}
        out.append({
            "name": a.get("PROJECT"),
            "address": a.get("PROJ_ADD"),
            "units": a.get("N_UNITS"),
            "low_income_units": a.get("LI_UNITS"),
            "year_placed_in_service": a.get("YR_PIS"),
            "bond_financed": a.get("BOND") == 1,
            "home_funds": a.get("HOME") == 1,
            "cdbg_funds": a.get("CDBG") == 1,
            "nonprofit_sponsor": a.get("NON_PROF") == 1,
            "lat": g.get("y"),
            "lon": g.get("x"),
        })
    out.sort(key=lambda p: -(p["units"] or 0))
    return out


def lookup_site(address):
    site = geocode(address)
    city = cities.city_for(site)
    if city is None:
        where = ", ".join(x for x in (site.get("city"), site.get("state_abbr")) if x) or "an unsupported area"
        raise LookupError_(f"This tool covers {cities.supported_names()} only. That address is in {where}.")
    lon, lat = site["lon"], site["lat"]

    jobs = {name: (_point_query, (layer, lon, lat)) for name, layer in HUD_LAYERS.items()}
    jobs["nearby_lihtc"] = (_nearby_lihtc, (lon, lat))
    jobs["nrhp"] = (_nrhp_listings, (site,))
    for key, layer in city["districts"].items():
        jobs["district:" + key] = (_district_names, (layer, lon, lat))

    results, errors = {}, {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(fn, *args) for name, (fn, args) in jobs.items()}
        for name, fut in futures.items():
            try:
                results[name] = fut.result()
            except Exception as e:  # one failed layer shouldn't sink the whole lookup
                errors[name] = str(e)

    dda_rows = results.get("dda") or []
    fmr_rows = results.get("fmr") or []
    pz_rows = results.get("promise_zone") or []
    oz_rows = results.get("opportunity_zone") or []
    flags = {
        "qct": bool(results.get("qct")) if "qct" in results else None,
        "dda": bool(dda_rows) if "dda" in results else None,
        "dda_name": dda_rows[0].get("DDA_NAME") if dda_rows else None,
        "opportunity_zone": bool(oz_rows) if "opportunity_zone" in results else None,
        "promise_zone": pz_rows[0].get("COMMUNITY") if pz_rows else None,
        "rural": site["urban_area"] is None,
        # Name of the individually listed National Register building at this address, if any.
        "nr_listed": (results.get("nrhp") or [{}])[0].get("name"),
    }
    fmr = None
    if fmr_rows:
        r = fmr_rows[0]
        fmr = {
            "area": r.get("FMR_AREANAME"),
            "studio": r.get("FMR_0BDR"), "one_br": r.get("FMR_1BDR"), "two_br": r.get("FMR_2BDR"),
            "three_br": r.get("FMR_3BDR"), "four_br": r.get("FMR_4BDR"),
        }
    districts = {key: results.get("district:" + key, []) for key in city["districts"]}
    return {
        "site": site,
        "city": city,
        "districts": districts,
        "flags": flags,
        "fair_market_rents": fmr,
        "nearby_lihtc": results.get("nearby_lihtc", []),
        "nr_listings": results.get("nrhp", []),
        "errors": errors,
    }


def _clean_query(text):
    """Keep letters, digits and a few address characters; anything else could break a map query."""
    return re.sub(r"[^A-Za-z0-9 #.,'-]", "", text).strip()[:80]


def _nola_suggest(text):
    street = re.split(r",", text)[0].strip().upper().replace("'", "''")
    if not re.match(r"^\d", street):
        return []
    variants = [street]
    if re.search(r"\bST\b", street):  # "St Claude" is stored as "Saint Claude"
        variants.append(re.sub(r"\bST\b(?=\s+[A-Z])", "SAINT", street, count=1))
    where = " OR ".join(f"UPPER(FULLADDR) LIKE '{v}%'" for v in variants)
    data = _get_json(NOLA_ADDRESSES, {
        "where": f"({where}) AND UNITID IS NULL AND STATUS = 'Current'",
        "outFields": "FULLADDR",
        "returnGeometry": "false",
        "returnDistinctValues": "true",
        "orderByFields": "FULLADDR",
        "resultRecordCount": MAX_SUGGESTIONS,
        "f": "json",
    }, timeout=8)
    return [f"{f['attributes']['FULLADDR']}, New Orleans, LA" for f in data.get("features", [])]


def _pdx_suggest(text):
    if not re.match(r"^\d", text):
        return []
    data = _get_json(PDX_SUGGEST, {"text": text, "maxSuggestions": MAX_SUGGESTIONS, "f": "json"}, timeout=8)
    # The service also covers suburbs (West Linn, Gresham...); only Portland addresses are supported here.
    return [s["text"] for s in data.get("suggestions", [])
            if not s.get("isCollection") and ", portland, or" in s["text"].lower()]


DIRECTIONS = {"N", "S", "E", "W", "NE", "NW", "SE", "SW"}
POST_TYPES = {"STREET": "St", "AVENUE": "Ave", "DRIVE": "Dr", "ROAD": "Rd", "BOULEVARD": "Blvd", "COURT": "Ct",
              "PLACE": "Pl", "LANE": "Ln", "CIRCLE": "Cir", "PARKWAY": "Pkwy", "HIGHWAY": "Hwy", "TERRACE": "Ter"}


def _words(text):
    """Address words in a comparable form: "100 East 4th Street" -> ["100", "E", "4TH", "ST"]; "04TH" -> "4TH"."""
    out = []
    for w in re.sub(r"[^A-Z0-9 ]", " ", text.upper()).split():
        w = STREET_WORDS.get(w, w)
        out.append(re.sub(r"^0+(?=\d)", "", w))
    return out


def _street_parts(text):
    """(house number, direction or None, first street word, typed words) from "100 E 4th St"; None if no street yet."""
    words = _words(text.split(",")[0])
    if len(words) < 2 or not words[0].isdigit():
        return None
    direction = words[1] if words[1] in DIRECTIONS and len(words) > 2 else None
    street = words[2] if direction else words[1]
    return int(words[0]), direction, street, words


def _keep_matching(candidates, typed):
    """Candidates whose street address starts with what was typed (the last typed word may be partial)."""
    out, seen = [], set()
    for full in candidates:
        words = _words(full.split(",")[0])
        key = (tuple(words), full.split(",")[1].strip() if "," in full else "")
        if key in seen:  # the same address listed twice (e.g. once without a ZIP code)
            continue
        if len(words) >= len(typed) and words[: len(typed) - 1] == typed[:-1] and words[len(typed) - 1].startswith(typed[-1]):
            seen.add(key)
            out.append(full)
    return out[:MAX_SUGGESTIONS]


def _query_points(url, where, fields, timeout=8):
    data = _get_json(url, {"where": where, "outFields": fields, "returnGeometry": "false",
                           "resultRecordCount": 40, "f": "json"}, timeout=timeout)
    return [f["attributes"] for f in data.get("features", [])]


def _sql(text):
    return text.replace("'", "''")


def _pc_suggest(text):
    parts = _street_parts(text)
    if not parts:
        return []
    number, direction, street, typed = parts
    prefix = f"{number} {direction + ' ' if direction else ''}{street}"
    # UGRC's City field is the postal city, so a few Park City mailing addresses are outside city limits;
    # the lookup itself still checks the city boundary.
    rows = _query_points(UT_ADDRESSES, f"AddNum = '{number}' AND City LIKE 'PARK CITY%' AND FullAdd LIKE '{_sql(prefix)}%'",
                         "FullAdd,ZipCode")
    return _keep_matching([f"{r['FullAdd']}, Park City, UT {r['ZipCode'] or ''}".strip() for r in rows], typed)


def _sd_suggest(text):
    parts = _street_parts(text)
    if not parts:
        return []
    number, direction, street, typed = parts
    # Numbered streets are stored with two digits ("04TH").
    stored = re.sub(r"^(\d)(?=\D|$)", r"0\1", street)
    where = f"ADDRJUR = 'SD' AND ADDRNMBR = {number} AND ADDRNAME LIKE '{_sql(stored)}%'"
    if direction:
        where += f" AND ADDRPDIR = '{direction}'"
    rows = _query_points(SD_ADDRESSES, where, "ADDRNMBR,ADDRPDIR,ADDRNAME,ADDRSFX,ADDRZIP")
    out = []
    for r in rows:
        name = re.sub(r"^0+(?=\d)", "", r["ADDRNAME"] or "")
        street_text = " ".join(x for x in (str(int(r["ADDRNMBR"])), r["ADDRPDIR"], name, r["ADDRSFX"]) if x)
        out.append(f"{street_text}, San Diego, CA {r['ADDRZIP'] or ''}".strip())
    return _keep_matching(out, typed)


def _sea_suggest(text):
    parts = _street_parts(text)
    if not parts:
        return []
    number, direction, street, typed = parts
    prefix = f"{number} {direction + ' ' if direction else ''}{street}"
    rows = _query_points(SEA_ADDRESSES, f"CITY = 'SEATTLE' AND UPPER(MAF_ADDRESS) LIKE '{_sql(prefix)}%'", "MAF_ADDRESS,ZIP")
    return _keep_matching([f"{r['MAF_ADDRESS']}, Seattle, WA {r['ZIP'] or ''}".strip() for r in rows], typed)


def _york_suggest(text):
    parts = _street_parts(text)
    if not parts:
        return []
    number, direction, street, typed = parts
    where = f"A3 = 'YORK' AND Add_Number = {number} AND UPPER(St_Name) LIKE '{_sql(street)}%'"
    rows = _query_points(NE_ADDRESSES, where, "Add_Number,St_PreDir,St_Name,St_PosTyp")
    out = []
    for r in rows:
        pre = (r["St_PreDir"] or "").strip().upper()
        pre = STREET_WORDS.get(pre, pre)
        post = (r["St_PosTyp"] or "").strip()
        post = POST_TYPES.get(post.upper(), post)
        name = (r["St_Name"] or "").strip()
        name = name.lower() if re.match(r"^\d", name) else name.title()
        out.append(f"{' '.join(x for x in (str(r['Add_Number']), pre, name, post) if x)}, York, NE 68467")
    return _keep_matching(out, typed)


# Which city's address service to ask; words after the first comma (city or state) narrow it down.
SUGGEST_SOURCES = [
    (_nola_suggest, ("new orleans", "louisiana", " la")),
    (_pdx_suggest, ("portland", "oregon", " or")),
    (_pc_suggest, ("park city", "utah", " ut")),
    (_sd_suggest, ("san diego", "california", " ca")),
    (_sea_suggest, ("seattle", "washington", " wa")),
    (_york_suggest, ("york", "nebraska", " ne")),
]


def suggest(text):
    """Address suggestions from each supported city's official address data as the user types (needs a house
    number and the start of the street first)."""
    text = _clean_query(text)
    if len(text) < 4 or not re.match(r"^\d+\s+\S", text):
        return []
    hint = " " + text.split(",", 1)[1].lower() if "," in text else ""
    named = [fn for fn, words in SUGGEST_SOURCES if any(w in hint for w in words)] if hint.strip() else []
    sources = named or [fn for fn, _ in SUGGEST_SOURCES]
    results = []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        for fut in [pool.submit(fn, text) for fn in sources]:
            try:
                results.extend(fut.result())
            except Exception:
                pass  # one city's service being slow or down shouldn't block the others
    return results[: MAX_SUGGESTIONS * 2]
