#!/usr/bin/env python3
"""
vegan_route_finder.py — Find genuinely good vegan restaurants near any location,
with travel time routing and opening-hour awareness.

Data sources (all free, no API key required):
  - OpenStreetMap / Nominatim   → geocoding
  - Overpass API                → restaurant + vegan tag search
  - OSRM                        → walking/driving/cycling travel times

Upgrade path:
  For actual review-text analysis (quality scoring, recency, "real" vegan reviews),
  add a Google Places API key via --places-api-key. The script will then fetch
  actual Google reviews for each candidate and score them against three signals:
  (1) vegan-specific keywords in recent reviews, (2) review recency, (3) proportion
  of vegan-option reviewers.

Usage:
  python3 vegan_route_finder.py "6 Napiershall Street, Glasgow" \\
    --time "14:00" --destination "Glasgow Central Station" --depart-by "15:30"

  python3 vegan_route_finder.py "Tuscany, Italy" \\
    --time "19:00" --mode driving --radius 20000
"""

import argparse
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

USER_AGENT = "HermesVeganFinder/1.0"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
OSRM_BASE = "https://router.project-osrm.org/route/v1"
NOMINATIM_SEARCH = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE = "https://nominatim.openstreetmap.org/reverse"
GOOGLE_PLACES_TEXTSEARCH = "https://maps.googleapis.com/maps/api/place/textsearch/json"
GOOGLE_PLACES_DETAILS = "https://maps.googleapis.com/maps/api/place/details/json"

NOMINATIM_RATE_LIMIT = 1.0
MAX_RETRIES = 3
RETRY_DELAY = 2.0

OSRM_PROFILES = {
    "driving": "driving",
    "walking": "foot",
    "cycling": "bike",
    "transit": "driving",  # OSRM doesn't do transit; fall back to driving
}

WALKING_SPEED_KMH = 5.0  # average walking pace for fallback calc

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def json_out(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))

def error_exit(msg, code=1):
    json_out({"error": msg, "status": "error"})
    sys.exit(code)

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _http(url, params=None, data_str=None, retries=MAX_RETRIES, silent=False):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    body = None
    if data_str:
        body = data_str.encode("utf-8")

    req = urllib.request.Request(url, data=body,
                                 headers={"User-Agent": USER_AGENT,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_err = str(exc)
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in {429, 502, 503, 504}:
                break
            time.sleep(RETRY_DELAY * attempt)
    msg = f"HTTP failed after {retries} attempts: {last_err}"
    if silent:
        raise RuntimeError(msg)
    error_exit(msg)

def overpass_query(query):
    post_data = "data=" + urllib.parse.quote(query)
    last_err = None
    for url in OVERPASS_URLS:
        try:
            return _http(url, data_str=post_data, retries=1)
        except (SystemExit, RuntimeError) as exc:
            last_err = str(exc)
            continue
    error_exit(f"All Overpass mirrors failed: {last_err or 'unknown'}")

# ---------------------------------------------------------------------------
# Geo helpers
# ---------------------------------------------------------------------------

def haversine_m(lat1, lon1, lat2, lon2):
    R = 6_371_000
    phi1 = math.radians(lat1); phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1); dlam = math.radians(lon2 - lon1)
    a = (math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlam/2)**2)
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))

# ---------------------------------------------------------------------------
# Nominatim
# ---------------------------------------------------------------------------

def nominatim_search(query, limit=3):
    time.sleep(NOMINATIM_RATE_LIMIT)
    return _http(NOMINATIM_SEARCH, params={"q": query, "format": "json", "limit": limit, "addressdetails": 1})

def geocode(query):
    results = nominatim_search(query, limit=1)
    if not results:
        error_exit(f"Could not geocode: {query}")
    r = results[0]
    return float(r["lat"]), float(r["lon"]), r.get("display_name", query)

# ---------------------------------------------------------------------------
# OSRM routing (with fallback for walking)
# ---------------------------------------------------------------------------

def osrm_route(o_lat, o_lon, d_lat, d_lon, mode):
    """Return (distance_m, duration_min) using OSRM, with fallback for walking."""
    profile = OSRM_PROFILES.get(mode, "driving")
    url = f"{OSRM_BASE}/{profile}/{o_lon},{o_lat};{d_lon},{d_lat}?overview=false&steps=false"
    
    try:
        data = _http(url, silent=True)
        if data.get("code") == "Ok":
            routes = data.get("routes", [])
            if routes:
                dist_m = routes[0].get("distance", 0)
                dur_s = routes[0].get("duration", 0)
                # Sanity check: if walking mode returns >20km/h, OSRM has no
                # walking data for this route — fall back to haversine estimate
                if mode == "walking" and dur_s > 0:
                    speed_kmh = (dist_m / 1000) / (dur_s / 3600)
                    if speed_kmh > 15:  # clearly not walking speed
                        dur_min = (dist_m / 1000) / WALKING_SPEED_KMH * 60
                        return round(dist_m, 1), round(dur_min, 1)
                return round(dist_m, 1), round(dur_s / 60, 1)
    except (RuntimeError, SystemExit):
        pass
    
    # Fallback: straight-line * 1.4 (typical road factor)
    straight = haversine_m(o_lat, o_lon, d_lat, d_lon)
    road_est = straight * 1.4
    if mode == "walking":
        dur_min = (road_est / 1000) / WALKING_SPEED_KMH * 60
    elif mode == "cycling":
        dur_min = (road_est / 1000) / 15 * 60
    else:
        dur_min = (road_est / 1000) / 40 * 60
    return round(road_est, 1), round(dur_min, 1)

# ---------------------------------------------------------------------------
# Opening hours parser (simple)
# ---------------------------------------------------------------------------

# Days of week mapping
DAYS = {"mo": 0, "tu": 1, "we": 2, "th": 3, "fr": 4, "sa": 5, "su": 6}

def is_open_at(opening_hours_str, check_time=None):
    """Simple check if a place is open at a given time based on OSM opening_hours.
    
    Handles common patterns like:
      Mo-Fr 09:00-17:00
      Mo,Th 12:00-22:00
      Mo-Sa 10:00-22:00; Su 12:00-18:00
      Mo-Th 12:00-14:00,17:00-22:00
      12:00-23:00 (no day restriction)
    Returns: "open", "closed", or "unknown"
    """
    if not opening_hours_str:
        return "unknown"
    
    if check_time is None:
        check_time = datetime.now()
    
    check_dow = check_time.weekday()  # 0=Monday
    check_hm = check_time.hour * 60 + check_time.minute
    
    # Normalise
    text = opening_hours_str.strip()
    
    # Split on ; for multiple rules
    rules = [r.strip() for r in text.split(";")]
    
    for rule in rules:
        # Parse day range if present
        day_part = None
        time_part = rule
        
        # Check for day prefix
        day_match = re.match(
            r'((?:Mo|Tu|We|Th|Fr|Sa|Su)[\s,\-]*(?:Mo|Tu|We|Th|Fr|Sa|Su)?[\s,\-]*(?:Mo|Tu|We|Th|Fr|Sa|Su)?[\s,\-]*(?:Mo|Tu|We|Th|Fr|Sa|Su)?)\s+(.+)',
            rule, re.IGNORECASE
        )
        if day_match:
            day_part = day_match.group(1).lower()
            time_part = day_match.group(2)
        
        # Check if this rule applies to today
        if day_part:
            day_names = re.findall(r'(mo|tu|we|th|fr|sa|su)', day_part)
            if not day_names:
                continue
            day_nums = [DAYS[d] for d in day_names]
            
            # Check for ranges like Mo-Fr
            range_match = re.match(r'(\w\w)\s*-\s*(\w\w)', day_part)
            if range_match:
                start_d = DAYS[range_match.group(1)]
                end_d = DAYS[range_match.group(2)]
                applicable = False
                if start_d <= end_d:
                    applicable = start_d <= check_dow <= end_d
                else:  # wraps around (e.g., Sa-We)
                    applicable = check_dow >= start_d or check_dow <= end_d
                if not applicable:
                    continue
            else:
                if check_dow not in day_nums:
                    continue
        else:
            # No day restriction — rule applies every day
            pass
        
        # Parse time ranges (may have multiple, e.g. "12:00-14:00,17:00-22:00")
        time_ranges = re.findall(r'(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})', time_part)
        if not time_ranges:
            continue
        
        for start_str, end_str in time_ranges:
            try:
                start_h, start_m = map(int, start_str.split(":"))
                end_h, end_m = map(int, end_str.split(":"))
                start_t = start_h * 60 + start_m
                end_t = end_h * 60 + end_m
                
                # Handle overnight hours (e.g., 22:00-02:00)
                if end_t <= start_t:
                    end_t += 1440
                    
                if start_t <= check_hm < end_t:
                    return "open"
            except ValueError:
                continue
    
    # If we matched a day but no time range worked
    if day_part:
        # Check if there's a "off" or "closed" for today
        if re.search(r'\boff\b|\bclosed\b', rule, re.IGNORECASE):
            return "closed"
    
    return "closed"

# ---------------------------------------------------------------------------
# Google Places API (upgrade path)
# ---------------------------------------------------------------------------

def fetch_google_reviews(api_key, place_name, lat, lon):
    """Fetch reviews for a place via Google Places API.
    Returns list of review dicts, or empty list on failure.
    """
    if not api_key:
        return []
    
    try:
        # Text search to find the place
        query = f"{place_name} {lat},{lon}"
        params = {"query": query, "key": api_key}
        search_data = _http(GOOGLE_PLACES_TEXTSEARCH, params=params, silent=True)
        
        if search_data.get("status") != "OK":
            return []
        
        candidates = search_data.get("results", [])
        if not candidates:
            return []
        
        # Get the closest match
        place_id = candidates[0].get("place_id")
        if not place_id:
            return []
        
        # Get details with reviews
        details_params = {
            "place_id": place_id,
            "fields": "name,rating,reviews,opening_hours,formatted_address,website,formatted_phone_number,price_level,types,editorial_summary,user_ratings_total",
            "key": api_key,
        }
        details_data = _http(GOOGLE_PLACES_DETAILS, params=details_params, silent=True)
        
        if details_data.get("status") != "OK":
            return []
        
        result = details_data.get("result", {})
        return {
            "place_id": place_id,
            "rating": result.get("rating"),
            "total_ratings": result.get("user_ratings_total", 0),
            "reviews": result.get("reviews", []),
            "google_hours": result.get("opening_hours", {}),
            "website": result.get("website"),
            "phone": result.get("formatted_phone_number"),
            "price_level": result.get("price_level"),
            "types": result.get("types", []),
        }
    except (RuntimeError, SystemExit, KeyError, json.JSONDecodeError):
        return []

def score_vegan_reviews(google_data):
    """Analyze Google reviews for vegan quality signals.
    
    Returns a dict with:
      - vegan_score: 0-10 rating based on review analysis
      - recent_vegan_reviews: count of vegan mentions in last 2 years
      - total_reviews_analyzed: how many reviews we looked at
      - key_highlights: list of positive vegan mentions
      - concerns: list of red flags (stale mentions, changed hands, etc.)
    """
    if not google_data or not google_data.get("reviews"):
        return {
            "vegan_score": None,
            "recent_vegan_reviews": 0,
            "total_reviews_analyzed": 0,
            "key_highlights": [],
            "concerns": [],
        }
    
    reviews = google_data["reviews"]
    now = datetime.now()
    
    vegan_keywords = [
        "vegan", "plant-based", "plant based", "dairy-free", "dairy free",
        "tofu", "tempeh", "seitan", "veggie", "vegetarian",
    ]
    fake_vegan_patterns = [
        r'\b(?:only|just|limited|few)\s+vegan',
        r'vegan\s+(?:afterthought|option|optional|friendly|friendly)',
        r'\b(?:not|no|without|skip|remove|omit)\s+(?:vegan|the\s+vegan)',
    ]
    praise_keywords = ["delicious", "amazing", "best", "incredible", "love", "great", 
                       "fantastic", "wonderful", "recommend", "gem", "hidden"]
    
    scored_reviews = []
    recent_vegan_count = 0
    highlights = []
    concerns = []
    
    for review in reviews:
        text = (review.get("text", "") or "").lower()
        rating = review.get("rating", 0)
        relative_time = review.get("relative_time_description", "")
        time_val = review.get("time", 0)
        
        # Convert timestamp to date
        review_date = datetime.fromtimestamp(time_val) if time_val else None
        
        # Check for vegan mentions
        has_vegan = any(kw in text for kw in vegan_keywords)
        
        if has_vegan:
            # Check if it's a real vegan review vs "not much vegan"
            is_fake = any(re.search(p, text) for p in fake_vegan_patterns)
            
            if not is_fake:
                scored_reviews.append({
                    "rating": rating,
                    "text_snippet": review.get("text", "")[:200],
                    "date": review_date,
                    "relative_time": relative_time,
                })
                
                # Count recent reviews (within last 2 years)
                if review_date and (now - review_date).days < 730:
                    recent_vegan_count += 1
                
                # Check for praise
                if any(p in text for p in praise_keywords):
                    highlights.append(review.get("text", "")[:150])
    
    # Calculate score
    base_score = 0
    if recent_vegan_count >= 5:
        base_score = 9
    elif recent_vegan_count >= 3:
        base_score = 7
    elif recent_vegan_count >= 1:
        base_score = 5
    elif google_data.get("rating"):
        base_score = 3  # No vegan reviews but good overall
    else:
        base_score = 1
    
    # Adjust for total rating
    overall_rating = google_data.get("rating", 0)
    if overall_rating >= 4.5:
        base_score += 1
    elif overall_rating < 3.5:
        base_score -= 1
    
    # Check recency concern
    if scored_reviews:
        latest_date = max((r["date"] for r in scored_reviews if r["date"]), default=None)
        if latest_date and (now - latest_date).days > 365:
            concerns.append(f"Last vegan review was {(now - latest_date).days // 30} months ago")
    
    return {
        "vegan_score": max(0, min(10, base_score)),
        "recent_vegan_reviews": recent_vegan_count,
        "total_reviews_analyzed": len(scored_reviews),
        "key_highlights": highlights[:3],
        "concerns": concerns[:3],
    }

# ---------------------------------------------------------------------------
# Core search: vegan restaurants via Overpass
# ---------------------------------------------------------------------------

def find_vegan_restaurants(lat, lon, radius_m=5000, limit=20):
    """Search for restaurants with vegan tags in the OSM database."""
    overpass_query_str = f"""
    [out:json][timeout:25];
    (
      node["amenity"="restaurant"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
      way["amenity"="restaurant"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
      node["amenity"="restaurant"]["diet:vegan"="only"](around:{radius_m},{lat},{lon});
      way["amenity"="restaurant"]["diet:vegan"="only"](around:{radius_m},{lat},{lon});
      node["amenity"="fast_food"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
      way["amenity"="fast_food"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
      node["amenity"="cafe"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
      way["amenity"="cafe"]["diet:vegan"="yes"](around:{radius_m},{lat},{lon});
    );
    out center {limit};
    """
    
    raw = overpass_query(overpass_query_str)
    elements = raw.get("elements", [])
    
    places = []
    for el in elements:
        if el["type"] == "way":
            center = el.get("center", {})
            el_lat = center.get("lat")
            el_lon = center.get("lon")
        else:
            el_lat = el.get("lat")
            el_lon = el.get("lon")
        
        if el_lat is None or el_lon is None:
            continue
        
        tags = el.get("tags", {})
        name = tags.get("name") or ""
        if not name:
            continue
        
        addr_parts = []
        for key in ("addr:housenumber", "addr:street", "addr:city"):
            v = tags.get(key)
            if v:
                addr_parts.append(v)
        address = ", ".join(addr_parts)
        
        dist_m = round(haversine_m(lat, lon, el_lat, el_lon))
        
        places.append({
            "name": name,
            "address": address,
            "lat": el_lat,
            "lon": el_lon,
            "distance_m": dist_m,
            "osm_type": el["type"],
            "osm_id": el.get("id", ""),
            "tags": {
                k: v for k, v in tags.items()
                if k not in ("name", "addr:housenumber", "addr:street", "addr:city")
            },
            "cuisine": tags.get("cuisine", ""),
            "hours": tags.get("opening_hours", ""),
            "phone": tags.get("phone", ""),
            "website": tags.get("website", ""),
            "diet_vegan_tag": tags.get("diet:vegan", ""),
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lon}",
        })
    
    places.sort(key=lambda p: p["distance_m"])
    return places[:limit]

def find_any_restaurants_with_vegan_mention(lat, lon, radius_m=5000, limit=20):
    """Fallback: find all restaurants, then filter those with vegan keywords in name or tags."""
    # Broader search: any restaurant + check tags for vegan indicators
    overpass_query_str = f"""
    [out:json][timeout:25];
    (
      node["amenity"="restaurant"](around:{radius_m},{lat},{lon});
      way["amenity"="restaurant"](around:{radius_m},{lat},{lon});
    );
    out center {limit};
    """
    
    raw = overpass_query(overpass_query_str)
    elements = raw.get("elements", [])
    
    vegan_indicators = re.compile(r'vegan|plant.based|vegetarian|veggie', re.IGNORECASE)
    
    places = []
    for el in elements:
        if el["type"] == "way":
            center = el.get("center", {})
            el_lat = center.get("lat")
            el_lon = center.get("lon")
        else:
            el_lat = el.get("lat")
            el_lon = el.get("lon")
        
        if el_lat is None or el_lon is None:
            continue
        
        tags = el.get("tags", {})
        name = tags.get("name") or ""
        if not name:
            continue
        
        # Check if name or any tag indicates vegan potential
        all_text = name + " " + json.dumps(tags)
        if not vegan_indicators.search(all_text):
            continue
        
        addr_parts = []
        for key in ("addr:housenumber", "addr:street", "addr:city"):
            v = tags.get(key)
            if v:
                addr_parts.append(v)
        address = ", ".join(addr_parts)
        
        dist_m = round(haversine_m(lat, lon, el_lat, el_lon))
        
        places.append({
            "name": name,
            "address": address,
            "lat": el_lat,
            "lon": el_lon,
            "distance_m": dist_m,
            "osm_type": el["type"],
            "osm_id": el.get("id", ""),
            "tags": {
                k: v for k, v in tags.items()
                if k not in ("name", "addr:housenumber", "addr:street", "addr:city")
            },
            "cuisine": tags.get("cuisine", ""),
            "hours": tags.get("opening_hours", ""),
            "phone": tags.get("phone", ""),
            "website": tags.get("website", ""),
            "diet_vegan_tag": tags.get("diet:vegan", ""),
            "maps_url": f"https://www.google.com/maps/search/?api=1&query={el_lat},{el_lon}",
        })
    
    places.sort(key=lambda p: p["distance_m"])
    return places[:limit]

# ---------------------------------------------------------------------------
# Main command
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Vegan Route Finder — find good vegan restaurants near you with travel routing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("location", nargs="+", help="Your current location (address, city, or place name)")
    parser.add_argument("--time", default=None, help="When you'll eat, e.g. '14:00' or '19:30' (default: now)")
    parser.add_argument("--destination", nargs="+", default=None, help="Where you're heading after (train station, hotel, etc.)")
    parser.add_argument("--depart-by", default=None, help="Latest time to leave the restaurant, e.g. '15:30'")
    parser.add_argument("--mode", default="walking", choices=["walking", "driving", "cycling", "transit"],
                        help="Travel mode (default: walking)")
    parser.add_argument("--radius", type=int, default=5000, help="Search radius in metres (default: 5000)")
    parser.add_argument("--limit", type=int, default=15, help="Max restaurants to show (default: 15)")
    parser.add_argument("--places-api-key", default=None, help="Google Places API key for review analysis (optional)")
    parser.add_argument("--day", default=None, help="Day of week for checking hours, e.g. 'Monday' (default: today)")
    parser.add_argument("--broad", action="store_true", default=False,
                        help="Also search restaurants without explicit vegan tag but with vegan indicators")
    parser.add_argument("--human", action="store_true", default=False,
                        help="Print human-readable summary instead of JSON")
    
    args = parser.parse_args()
    
    location_str = " ".join(args.location)
    dest_str = " ".join(args.destination) if args.destination else None
    api_key = args.places_api_key
    
    # --- Step 1: Geocode the location ---
    lat, lon, display_name = geocode(location_str)
    
    # --- Step 2: Determine check time ---
    check_time = datetime.now()
    if args.time:
        try:
            hour, minute = map(int, args.time.split(":"))
            check_time = check_time.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            error_exit(f"Invalid time format: {args.time}. Use HH:MM (24h).")
    
    if args.day:
        day_map = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                   "friday": 4, "saturday": 5, "sunday": 6}
        target_dow = day_map.get(args.day.lower())
        if target_dow is not None:
            days_ahead = (target_dow - check_time.weekday()) % 7
            check_time += timedelta(days=days_ahead)
    
    # --- Step 3: Find vegan restaurants ---
    results = find_vegan_restaurants(lat, lon, args.radius, args.limit)
    
    if not results and args.broad:
        results = find_any_restaurants_with_vegan_mention(lat, lon, args.radius, args.limit)
        search_mode = "broad"
    elif results:
        search_mode = "strict"  # diet:vegan=yes tagged
    else:
        search_mode = "none"
    
    if not results:
        # Try broader search automatically
        results = find_any_restaurants_with_vegan_mention(lat, lon, args.radius, args.limit)
        if results:
            search_mode = "broad"
        else:
            # Return empty result gracefully
            json_out({
                "status": "empty",
                "location": {"lat": lat, "lon": lon, "display_name": display_name},
                "check_time": check_time.isoformat(),
                "message": f"No vegan-friendly restaurants found within {args.radius}m of {location_str}. Try increasing the radius with --radius.",
                "results": [],
            })
            return
    
    # --- Step 4: Enrich each place ---
    enriched = []
    for place in results:
        p_lat = place["lat"]
        p_lon = place["lon"]
        
        # Travel from start to restaurant
        dist_to, dur_to = osrm_route(lat, lon, p_lat, p_lon, args.mode)
        
        # Travel from restaurant to destination (if given)
        dist_after = None
        dur_after = None
        if dest_str:
            try:
                d_lat, d_lon, _ = geocode(dest_str)
                dist_after, dur_after = osrm_route(p_lat, p_lon, d_lat, d_lon, args.mode)
            except SystemExit:
                pass  # geocode failed, skip destination routing
        
        # Check opening hours
        hours_status = is_open_at(place.get("hours", ""), check_time)
        
        # Google Places review analysis (if API key provided)
        google_data = None
        review_score = None
        if api_key:
            google_data = fetch_google_reviews(api_key, place["name"], p_lat, p_lon)
            review_score = score_vegan_reviews(google_data)
        
        # Build vegan tag info
        vegan_tag = place.get("diet_vegan_tag", "")
        if vegan_tag == "yes":
            vegan_level = "Vegan options"
        elif vegan_tag == "only":
            vegan_level = "Fully vegan"
        else:
            vegan_level = "Mentioned"
        
        enriched.append({
            "name": place["name"],
            "address": place["address"],
            "cuisine": place.get("cuisine", ""),
            "vegan_level": vegan_level,
            "distance_from_start_m": dist_to,
            "travel_time_min": dur_to,
            "travel_mode": args.mode,
            "open_at_check_time": hours_status,
            "opening_hours": place.get("hours", ""),
            "phone": place.get("phone", ""),
            "website": place.get("website", ""),
            "maps_url": place["maps_url"],
            "lat": p_lat,
            "lon": p_lon,
            # Destination routing
            "distance_to_destination_m": dist_after,
            "travel_to_destination_min": dur_after,
            # Vegan review analysis
            "review_analysis": review_score,
            "google_rating": google_data.get("rating") if google_data else None,
            "google_total_ratings": google_data.get("total_ratings") if google_data else None,
        })
    
    # --- Step 5: Score and rank ---
    # Chain restaurant penalizer
    CHAINS = {"pret a manger", "yo! sushi", "subway", "mcdonald's", "burger king",
              "kfc", "starbucks", "costa", "greggs", "wasabi", "itsu", "leon",
              "taco bell", "domino's", "pizza hut"}
    
    def compute_priority(p):
        score = 0
        name_lower = p["name"].lower()
        
        # 🚩 Penalize chain restaurants
        if name_lower in CHAINS or any(c in name_lower for c in CHAINS):
            score -= 30
        
        # 🌱 Boost dedicated vegan establishments
        if "vegan" in name_lower or "mono" in name_lower or "plant" in name_lower:
            score += 35
        if p["vegan_level"] == "Fully vegan":
            score += 30
        elif p["vegan_level"] == "Vegan options":
            score += 15
        
        # 🍛 Cuisine bonus (some cuisines traditionally vegan-friendly)
        cuisine = (p.get("cuisine", "") or "").lower()
        vegan_friendly_cuisines = {"indian", "sri lankan", "sri_lankan", "ethiopian",
                                    "middle eastern", "thai", "vietnamese", "mexican",
                                    "japanese", "chinese", "italian"}  # italian = marinara/pasta
        if any(c in cuisine for c in vegan_friendly_cuisines):
            score += 8
        
        # ✅ Open status
        if p["open_at_check_time"] == "open":
            score += 40
        elif p["open_at_check_time"] == "unknown":
            score += 10
        
        # 📏 Distance (closer = better, max 15 points)
        dist_km = p["distance_from_start_m"] / 1000
        score += max(0, 15 - dist_km * 3)
        
        # 🚶 Travel time to start (shorter = better)
        score += max(0, 10 - p["travel_time_min"] * 0.15)
        
        # 🏁 Travel time to destination (shorter = better — important for schedules!)
        if p["travel_to_destination_min"] is not None:
            score += max(0, 20 - p["travel_to_destination_min"] * 0.4)
        else:
            score += 5
        
        # 📊 Google rating
        if p["google_rating"]:
            score += p["google_rating"] * 2
        
        # Review analysis (if available with API key)
        if p.get("review_analysis") and p["review_analysis"].get("vegan_score") is not None:
            score += p["review_analysis"]["vegan_score"] * 1.5
            # Penalty for concerns
            if p["review_analysis"].get("concerns"):
                score -= 5 * len(p["review_analysis"]["concerns"])
        
        return round(score, 1)
    
    enriched.sort(key=compute_priority, reverse=True)
    
    # --- Step 6: Build timeline if destination & time known ---
    timeline = None
    if dest_str and args.time and args.depart_by:
        if enriched:
            best = enriched[0]
            timeline = {
                "location": display_name,
                "destination": dest_str,
                "check_time": check_time.strftime("%H:%M"),
                "latest_depart": args.depart_by,
                "recommendation": best["name"],
                "steps": [
                    {"time": check_time.strftime("%H:%M"), "action": f"Arrive at {best['name']}"},
                    {"time": "Dine", "action": f"Eat (~45-60 min)"},
                    {"time": args.depart_by, "action": f"Leave restaurant → {dest_str} ({best['travel_to_destination_min']} min {args.mode})"},
                ],
            }
    
    # --- Output ---
    output = {
        "status": "success",
        "search_mode": search_mode,
        "location": {
            "query": location_str,
            "display_name": display_name,
            "lat": lat,
            "lon": lon,
        },
        "check_time": check_time.isoformat(),
        "search_radius_m": args.radius,
        "travel_mode": args.mode,
        "has_review_analysis": bool(api_key),
        "results_count": len(enriched),
        "results": enriched,
    }
    
    if dest_str:
        output["destination"] = {"query": dest_str}
    if timeline:
        output["timeline"] = timeline
    
    if args.human:
        print(format_human_readable(output))
    else:
        json_out(output)


def format_human_readable(data):
    """Format the JSON output as a human-friendly summary table string."""
    lines = []
    
    if data.get("status") == "empty":
        return f"🌱 No vegan-friendly restaurants found within the search area.\n{data.get('message', '')}"
    
    results = data.get("results", [])
    if not results:
        return "🌱 No results found."
    
    # Header info
    loc = data.get("location", {})
    dest = data.get("destination", {})
    lines.append(f"📍 **Location:** {loc.get('display_name', 'Unknown')}")
    if dest:
        lines.append(f"🎯 **Destination:** {dest.get('query', 'Unknown')}")
    lines.append(f"⏰ **Time:** {data.get('check_time', 'Now')[:16].replace('T', ' ')} | 🚶 **Mode:** {data.get('travel_mode', 'walking')} | 📏 **Radius:** {data.get('search_radius_m', 0)}m\n")
    
    # Timeline
    timeline = data.get("timeline")
    if timeline:
        lines.append("**Suggested Timeline:**")
        for step in timeline["steps"]:
            lines.append(f"  • {step['time']} — {step['action']}")
        lines.append(f"  ➡️ **Best pick: {timeline['recommendation']}**\n")
    
    # Results table
    lines.append(f"**Results ({len(results)} found)**")
    lines.append("")
    lines.append(f"{'#':<3} {'Name':<28} {'Type':<18} {'Dist':<8} {'To Dest':<10} {'Open?':<8} {'Score':<6}")
    lines.append(f"{'—'*3} {'—'*28} {'—'*18} {'—'*8} {'—'*10} {'—'*8} {'—'*6}")
    
    for i, p in enumerate(results, 1):
        name = p["name"][:27]
        cuisine = (p.get("cuisine", "") or "")[:17]
        dist = f"{p['distance_from_start_m']}m"
        
        if p.get("travel_to_destination_min") is not None:
            td = f"{p['travel_to_destination_min']}min"
        else:
            td = "—"
        
        open_status = p.get("open_at_check_time", "unknown")
        open_icon = {"open": "✅", "closed": "❌", "unknown": "❓"}.get(open_status, "❓")
        
        # Compute display score
        vegan_lvl = p.get("vegan_level", "")
        if vegan_lvl == "Fully vegan":
            vegan_badge = "🌱"
        elif vegan_lvl == "Vegan options":
            vegan_badge = "🥬"
        else:
            vegan_badge = "🌿"
        
        review_info = ""
        if p.get("review_analysis") and p["review_analysis"].get("vegan_score") is not None:
            review_info = f" R{p['review_analysis']['vegan_score']}"
        elif p.get("google_rating"):
            review_info = f" ⭐{p['google_rating']}"
        
        score_display = f"{vegan_badge}{review_info}"
        
        lines.append(f"{i:<3} {name:<28} {cuisine:<18} {dist:<8} {td:<10} {open_icon:<8} {score_display:<6}")
    
    lines.append("")
    
    # Concerns section
    has_issues = False
    for p in results[:5]:
        ra = p.get("review_analysis")
        if ra and ra.get("concerns"):
            if not has_issues:
                lines.append("**⚠️ Concerns:**")
                has_issues = True
            for c in ra["concerns"]:
                lines.append(f"  • {p['name']}: {c}")
    
    # Details section for top picks
    if results:
        lines.append("")
        lines.append("**Top Picks Detail:**")
        for i, p in enumerate(results[:5]):
            open_icon = {"open": "✅ Open", "closed": "❌ Closed", "unknown": "❓ Unknown"}.get(p.get("open_at_check_time", "unknown"), "❓")
            lines.append(f"")
            lines.append(f"**{i+1}. {p['name']}**")
            lines.append(f"   📍 {p.get('address', 'No address')} ({p['distance_from_start_m']}m)")
            lines.append(f"   🍽️  {p.get('cuisine', 'Various')} | {open_icon} | Hours: {p.get('opening_hours', 'Unknown')}")
            if p.get("phone"):
                lines.append(f"   📞 {p['phone']}")
            lines.append(f"   🗺️ [View on Maps]({p['maps_url']})")
            if p.get("travel_to_destination_min") is not None:
                lines.append(f"   🚶 {p['travel_to_destination_min']} min to destination by {p['travel_mode']}")
    
    return "\n".join(lines)


if __name__ == "__main__":
    main()