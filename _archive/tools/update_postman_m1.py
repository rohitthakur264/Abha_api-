import json

col_file = 'ProDoc_ABDM_APIs_Postman_Collection.json'
with open(col_file, 'r', encoding='utf-8') as f:
    col = json.load(f)

for item in col.get('item', []):
    if 'Flow 4' in item.get('name', ''):
        for sub in item.get('item', []):
            sname = sub.get('name', '')
            req = sub.get('request', {})
            if 'Send OTP' in sname:
                sub['name'] = '1. Send OTP (Verify via ABHA Number - Using ABHA OTP)'
                req['body']['raw'] = json.dumps({
                    'abhaNumber': '91-0000-0000-0001',
                    'patientId': '1'
                }, indent=2)
                sub['event'] = [{
                    'listen': 'test',
                    'script': {
                        'type': 'text/javascript',
                        'exec': [
                            'var jsonData = pm.response.json();',
                            'if (jsonData.transactionId || jsonData.txnId) {',
                            '    pm.environment.set("txnId", jsonData.transactionId || jsonData.txnId);',
                            '    pm.collectionVariables.set("txnId", jsonData.transactionId || jsonData.txnId);',
                            '}'
                        ]
                    }
                }]
                print('Updated Send OTP')
            elif 'Verify OTP' in sname:
                sub['name'] = '2. Verify OTP (Auto-fetches Profile via X-token & Saves to MySQL)'
                req['body']['raw'] = json.dumps({
                    'patientId': '1',
                    'transactionId': '{{txnId}}',
                    'otp': '951082'
                }, indent=2)
                print('Updated Verify OTP')

with open(col_file, 'w', encoding='utf-8') as f:
    json.dump(col, f, indent=2)

print('Postman collection saved successfully!')
