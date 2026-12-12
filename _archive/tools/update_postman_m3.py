import json

with open("ProDoc_ABDM_APIs_Postman_Collection.json", "r", encoding="utf-8") as f:
    d = json.load(f)

for item in d["item"]:
    if "M3" in item["name"]:
        for sub in item["item"]:
            if "14.2" in sub["name"]:
                b = json.loads(sub["request"]["body"]["raw"])
                b["transactionId"] = "<TRANSFER_TXN_UUID>"
                b["patientId"] = "145"
                sub["request"]["body"]["raw"] = json.dumps(b, indent=2)
                sub["request"]["description"] = "Direct HIU receiver for Calling Data push URL (Image 8 matching NHA collection). Strictly requires a valid transactionId matching an existing HI transfer record (no patientId fallback)."
                print("Updated API 14.2 body and description in Postman collection!")

with open("ProDoc_ABDM_APIs_Postman_Collection.json", "w", encoding="utf-8") as f:
    json.dump(d, f, indent=2)

print("Saved Postman collection successfully.")
