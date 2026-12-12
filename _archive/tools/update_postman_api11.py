import json

path = 'ProDoc_ABDM_APIs_Postman_Collection.json'
with open(path, 'r', encoding='utf-8') as f:
    coll = json.load(f)

def update_collection(items):
    for it in items:
        if 'item' in it:
            update_collection(it['item'])
        elif '11' in it.get('name', ''):
            body_dict = {
                "patientId": "145",
                "patientAbhaAddress": "patient@sbx",
                "purpose": "CAREMGT",
                "hiTypes": [
                    "OPConsultation",
                    "DiagnosticReport",
                    "Prescription"
                ],
                "fromDate": "2024-01-01T00:00:00.000Z",
                "toDate": "2026-11-25T23:59:59.000Z"
            }
            it['request']['body']['raw'] = json.dumps(body_dict, indent=2)
            it['request']['description'] = (
                "ProDoc API 11: Initiate Consent Request (M3 HIU).\n"
                "Supports BOTH formats:\n"
                "1. Clean flat JSON format (patientId, patientAbhaAddress, purpose='CAREMGT', hiTypes, fromDate, toDate)\n"
                "2. Official NHA ABDM Gateway nested JSON format with {\"consent\": {...}}"
            )
            print("Successfully updated API 11 in collection!")

update_collection(coll.get('item', []))

with open(path, 'w', encoding='utf-8') as f:
    json.dump(coll, f, indent=2)
print("Saved ProDoc_ABDM_APIs_Postman_Collection.json")
