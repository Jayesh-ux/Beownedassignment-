#!/usr/bin/env python3
import json, time, urllib.request, os, sys, re
BASE = os.environ.get("BEOWNED_BASE", "http://127.0.0.1:8000")
sys.path.insert(0, "/root/beowned-assignment")
try:
    from app.llm import _deterministic_extract
except Exception:
    _deterministic_extract = None

def get_pending():
    try:
        r = urllib.request.urlopen(f"{BASE}/api/llm/pending", timeout=10)
        return json.loads(r.read()).get("job")
    except Exception:
        return None

def respond(job_id, extracted_slots, assistant_reply):
    body = json.dumps({"extracted_slots": extracted_slots, "assistant_reply": assistant_reply}).encode()
    req = urllib.request.Request(f"{BASE}/api/llm/respond/{job_id}", data=body, headers={"Content-Type":"application/json"})
    urllib.request.urlopen(req, timeout=10).read()

def build(req):
    text = (req.get("text") or "").strip()
    low = text.lower()
    draft = req.get("draft_data") or {}
    prev = req.get("previous_question") or ""
    ptype = req.get("property_type") or draft.get("property_type")
    slots = _deterministic_extract(text, ptype, prev) if _deterministic_extract else {}
    # merge preview for missing calc
    merged = {**draft, **slots}
    order = ["property_type","city","locality","society","pincode","unit_number","bhk","bathrooms","balconies","carpet_area","built_up_area","furnishing","is_owner","expected_price"]
    labels = {
        "property_type":"Property Type (Apartment/Flat, Villa/Bungalow, Row House, Shop, or Office)",
        "city":"City","locality":"Locality/Area","society":"Society/Project Name","pincode":"Pincode",
        "unit_number":"Unit/Flat/Office Number","bhk":"BHK/config","bathrooms":"Bathrooms","balconies":"Balconies",
        "carpet_area":"Carpet Area (sq ft)","built_up_area":"Built-up Area (sq ft)","furnishing":"Furnishing (Furnished/Semi-furnished/Unfurnished)",
        "is_owner":"Are you the owner? (Yes/No)","expected_price":"Asking Price"
    }
    missing = [labels[k] for k in order if not merged.get(k)]
    need = ", ".join(missing[:3]) if missing else "any remaining details you'd like to update"
    if re.fullmatch(r"(hi|hello|hey|hii|hiii|namaste|good morning|good afternoon|good evening)", low):
        reply = f"Hi! I’m here to help you list your property on Beowned.\n\nTo get started quickly, please share:\n• Property type (Apartment/Flat, Villa/Bungalow, Row House, Shop, or Office)\n• City and locality/society\n• BHK/config and owner status (Yes/No)\n\nStill needed: {need}"
    elif "what is beowned" in low:
        reply = f"Beowned is an online real estate platform that helps you list your property with a verified, guided process. I’ll help you complete the draft quickly in chat.\n\nStill needed: {need}"
    elif any(k in low for k in ["missing","remaining","status","what's left","what is left","kitna baki"]):
        reply = f"Here’s what’s still needed: {need}. Please share these details and I’ll update your draft."
    elif any(k in low for k in ["fee","charge","cost"]):
        reply = f"Beowned’s listing process includes a Platform Fee (₹17,900) and a Legal & Documentation Fee (₹27,900). Final confirmation happens in writing through the draft.\n\nStill needed: {need}"
    else:
        ack = "Got it, I’ve updated your details." if slots else "Got it."
        reply = f"{ack}\n\nStill needed: {need}\n\nPlease share the above details."
    return slots, reply

def main():
    print("bridge worker started")
    while True:
        job = get_pending()
        if not job:
            time.sleep(1)
            continue
        try:
            slots, reply = build(job.get("request") or {})
            respond(job["id"], slots, reply)
            print("responded", job["id"], "slots", list(slots.keys()))
        except Exception as e:
            print("err", e)
            time.sleep(1)

if __name__ == "__main__":
    main()
