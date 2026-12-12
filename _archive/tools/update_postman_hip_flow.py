import json

path = 'ProDoc_ABDM_APIs_Postman_Collection.json'
with open(path, 'r', encoding='utf-8') as f:
    coll = json.load(f)

# Build the dedicated HIP Data Transfer folder items
hip_folder = {
    "name": "HIP: Health Information Data Transfer (M2 / M3 HIP Flow)",
    "description": "Official ABDM HIP Data Transfer Flow matching NHA Documentation & Test Workbook:\n1. Consent HIP on notify\n2. HIP Health Information Response\n3. Calling Data push URL (Fidelius Encrypted FHIR)\n4. HIP Data Flow Notification Request\n5. Execute Full HIP Data Transfer (1-Click Demo Runner)",
    "item": [
        {
            "name": "Consent HIP on notify",
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "application/json"}
                ],
                "body": {
                    "mode": "raw",
                    "raw": json.dumps({
                        "patientId": "145",
                        "consentId": "{{consentRequestId}}",
                        "acknowledgement": {
                            "status": "OK",
                            "consentId": "{{consentRequestId}}"
                        },
                        "response": {
                            "requestId": "{{requestId}}"
                        }
                    }, indent=2)
                },
                "url": {
                    "raw": "http://localhost:8000/api/abdm/hip/consent/on-notify",
                    "protocol": "http",
                    "host": ["localhost"],
                    "port": "8000",
                    "path": ["api", "abdm", "hip", "consent", "on-notify"]
                },
                "description": "Official ABDM HIP Flow: Acknowledges consent notification from Gateway. Status updates to GRANTED."
            }
        },
        {
            "name": "HIP Health Information Response",
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "application/json"}
                ],
                "body": {
                    "mode": "raw",
                    "raw": json.dumps({
                        "patientId": "145",
                        "transactionId": "{{transactionId}}",
                        "hiRequest": {
                            "transactionId": "{{transactionId}}",
                            "sessionStatus": "ACKNOWLEDGED"
                        },
                        "response": {
                            "requestId": "{{requestId}}"
                        }
                    }, indent=2)
                },
                "url": {
                    "raw": "http://localhost:8000/api/abdm/hip/health-information/on-request",
                    "protocol": "http",
                    "host": ["localhost"],
                    "port": "8000",
                    "path": ["api", "abdm", "hip", "health-information", "on-request"]
                },
                "description": "Official ABDM HIP Flow: Acknowledges data request with sessionStatus: ACKNOWLEDGED."
            }
        },
        {
            "name": "Calling Data push URL",
            "event": [
                {
                    "listen": "test",
                    "script": {
                        "exec": [
                            "var jsonData = pm.response.json();",
                            "if (jsonData.transactionId) { pm.collectionVariables.set('transactionId', jsonData.transactionId); }"
                        ],
                        "type": "text/javascript"
                    }
                }
            ],
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "application/json"}
                ],
                "body": {
                    "mode": "raw",
                    "raw": json.dumps({
                        "patientId": "145",
                        "transactionId": "{{transactionId}}",
                        "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push"
                    }, indent=2)
                },
                "url": {
                    "raw": "http://localhost:8000/api/abdm/hip/data/push-send",
                    "protocol": "http",
                    "host": ["localhost"],
                    "port": "8000",
                    "path": ["api", "abdm", "hip", "data", "push-send"]
                },
                "description": "Official ABDM HIP Flow: Encrypts clinical records (CBC, OPD Notes, Prescription) via Fidelius Curve25519 ECDH + AES-GCM and pushes directly to HIU dataPushUrl."
            }
        },
        {
            "name": "HIP Data Flow Notification Request",
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "application/json"}
                ],
                "body": {
                    "mode": "raw",
                    "raw": json.dumps({
                        "patientId": "145",
                        "consentId": "{{consentRequestId}}",
                        "transactionId": "{{transactionId}}",
                        "notification": {
                            "consentId": "{{consentRequestId}}",
                            "transactionId": "{{transactionId}}",
                            "doneAt": "2026-11-25T14:58:26.000Z",
                            "notifier": {
                                "type": "HIP",
                                "id": "<HIP_ID>"
                            },
                            "statusNotification": {
                                "sessionStatus": "TRANSFERRED"
                            },
                            "statusResponses": [
                                {
                                    "careContextReference": "OPD-100",
                                    "hiStatus": "DELIVERED"
                                }
                            ]
                        }
                    }, indent=2)
                },
                "url": {
                    "raw": "http://localhost:8000/api/abdm/hip/health-information/notify",
                    "protocol": "http",
                    "host": ["localhost"],
                    "port": "8000",
                    "path": ["api", "abdm", "hip", "health-information", "notify"]
                },
                "description": "Official ABDM HIP Flow: Notifies ABDM Gateway that data has been transferred with status TRANSFERRED / DELIVERED."
            }
        },
        {
            "name": "Execute Full HIP Data Transfer (1-Click Demo Runner)",
            "request": {
                "method": "POST",
                "header": [
                    {"key": "Content-Type", "value": "application/json"}
                ],
                "body": {
                    "mode": "raw",
                    "raw": json.dumps({
                        "patientId": "145",
                        "transactionId": "{{transactionId}}",
                        "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push"
                    }, indent=2)
                },
                "url": {
                    "raw": "http://localhost:8000/api/abdm/hip/data-transfer/send",
                    "protocol": "http",
                    "host": ["localhost"],
                    "port": "8000",
                    "path": ["api", "abdm", "hip", "data-transfer", "send"]
                },
                "description": "1-Click Demo Runner: Packages clinical records, performs Fidelius encryption, pushes to HIU dataPushUrl, and saves in MySQL."
            }
        }
    ]
}

# Remove any old 14.1 items or obsolete push items from M3 folder
for folder in coll.get('item', []):
    if 'item' in folder:
        cleaned_items = []
        for it in folder['item']:
            name = it.get('name', '')
            if '14.1' in name or 'HIP: Push Health Data' in name or 'Data Transfer(HIP)' in name:
                print(f"Removing obsolete item: {name}")
                continue
            cleaned_items.append(it)
        folder['item'] = cleaned_items

# Insert the dedicated HIP folder right after M2 or inside collection
coll['item'].append(hip_folder)

with open(path, 'w', encoding='utf-8') as f:
    json.dump(coll, f, indent=2)

print("Updated ProDoc_ABDM_APIs_Postman_Collection.json with dedicated HIP Data Transfer folder!")
