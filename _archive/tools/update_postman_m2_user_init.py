import json

path = 'ProDoc_ABDM_APIs_Postman_Collection.json'
with open(path, 'r', encoding='utf-8') as f:
    coll = json.load(f)

# Check if folder already exists
existing = [i for i in coll.get('item', []) if 'User-Initiated' in i.get('name', '')]
if existing:
    print("User-Initiated folder already present in collection.")
else:
    user_init_folder = {
        "name": "M2: User-Initiated Linking & SMS Notify (Vasa Cases 601-607)",
        "description": "Vasa Certification M2 Mandatory Flows:\n- USER_INIT_LINK_603 / 606: Discover care contexts\n- USER_INIT_LINK_604 / 605: Link care context on init\n- USER_INIT_LINK_607: Link care context on confirm\n- HIP_INIT_NOTIFY_HIECM: Deep Link SMS Notification",
        "item": [
            {
                "name": "User-Init 1: Discover Patient Care Contexts",
                "request": {
                    "method": "POST",
                    "header": [
                        {"key": "Content-Type", "value": "application/json"}
                    ],
                    "body": {
                        "mode": "raw",
                        "raw": json.dumps({
                            "requestId": "{{$guid}}",
                            "timestamp": "2026-11-26T10:00:00.000Z",
                            "transactionId": "{{$guid}}",
                            "patient": {
                                "id": "patient@sbx",
                                "verifiedIdentifiers": [
                                    {"type": "MOBILE", "value": "+91-9999999999"}
                                ],
                                "unverifiedIdentifiers": [],
                                "name": "Sample Patient",
                                "gender": "M",
                                "yearOfBirth": 2008
                            }
                        }, indent=2)
                    },
                    "url": {
                        "raw": "http://localhost:8000/api/abdm/hip/patient/care-context/discover",
                        "protocol": "http",
                        "host": ["localhost"],
                        "port": "8000",
                        "path": ["api", "abdm", "hip", "patient", "care-context", "discover"]
                    },
                    "description": "Vasa Case USER_INIT_LINK_603 / 606: ABDM Gateway discovers patient records by mobile/ABHA. HIP auto-returns unlinked care contexts and answers /on-discover."
                }
            },
            {
                "name": "User-Init 2: Link Care Context Init",
                "request": {
                    "method": "POST",
                    "header": [
                        {"key": "Content-Type", "value": "application/json"}
                    ],
                    "body": {
                        "mode": "raw",
                        "raw": json.dumps({
                            "requestId": "{{$guid}}",
                            "timestamp": "2026-11-26T10:00:00.000Z",
                            "transactionId": "{{$guid}}",
                            "patient": {
                                "referenceNumber": "145",
                                "careContexts": [
                                    {"referenceNumber": "OPD-2026-00145"}
                                ]
                            }
                        }, indent=2)
                    },
                    "url": {
                        "raw": "http://localhost:8000/api/abdm/hip/link/care-context/init",
                        "protocol": "http",
                        "host": ["localhost"],
                        "port": "8000",
                        "path": ["api", "abdm", "hip", "link", "care-context", "init"]
                    },
                    "description": "Vasa Case USER_INIT_LINK_604 / 605: Gateway initiates linking. HIP generates link reference and answers /on-init."
                }
            },
            {
                "name": "User-Init 3: Link Care Context Confirm",
                "request": {
                    "method": "POST",
                    "header": [
                        {"key": "Content-Type", "value": "application/json"}
                    ],
                    "body": {
                        "mode": "raw",
                        "raw": json.dumps({
                            "requestId": "{{$guid}}",
                            "timestamp": "2026-11-26T10:00:00.000Z",
                            "confirmation": {
                                "linkRefNumber": "{{$guid}}",
                                "token": "123456"
                            }
                        }, indent=2)
                    },
                    "url": {
                        "raw": "http://localhost:8000/api/abdm/hip/link/care-context/confirm",
                        "protocol": "http",
                        "host": ["localhost"],
                        "port": "8000",
                        "path": ["api", "abdm", "hip", "link", "care-context", "confirm"]
                    },
                    "description": "Vasa Case USER_INIT_LINK_607: Patient enters OTP. Gateway confirms. HIP marks contexts LINKED and answers /on-confirm."
                }
            },
            {
                "name": "M2 SMS: Deep Link SMS Notify",
                "request": {
                    "method": "POST",
                    "header": [
                        {"key": "Content-Type", "value": "application/json"}
                    ],
                    "body": {
                        "mode": "raw",
                        "raw": json.dumps({
                            "phoneNo": "9999999999",
                            "hipId": "<HIP_ID>",
                            "hipName": "Your Healthcare Facility"
                        }, indent=2)
                    },
                    "url": {
                        "raw": "http://localhost:8000/api/abdm/hip/sms/notify",
                        "protocol": "http",
                        "host": ["localhost"],
                        "port": "8000",
                        "path": ["api", "abdm", "hip", "sms", "notify"]
                    },
                    "description": "Vasa Case HIP_INIT_NOTIFY_HIECM: Sends SMS notification with deep link to patient's mobile."
                }
            }
        ]
    }

    # Insert right after Flow 3: Care Context Linking
    insert_idx = 4
    for idx, item in enumerate(coll.get('item', [])):
        if 'Care Context Linking' in item.get('name', ''):
            insert_idx = idx + 1
            break
    coll['item'].insert(insert_idx, user_init_folder)

    with open(path, 'w', encoding='utf-8') as f:
        json.dump(coll, f, indent=2)
    print("Added M2 User-Initiated Linking folder to Postman collection successfully!")
