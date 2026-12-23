from __future__ import annotations

# Confirmed against TMS_BASE_URL/ in phase 00.
TENANTS = "/v1/sandbox/tenants"
SANDBOX_NDR = "/v1/sandbox/ndr"
NDR_LIST = "/v1/ndr"
SHIPMENT = "/v1/shipments/{awb}"
REATTEMPT = "/v1/shipments/{awb}/reattempt"
ADDRESS = "/v1/shipments/{awb}/address"
PAYMENT_MODE = "/v1/shipments/{awb}/payment-mode"
RTO = "/v1/shipments/{awb}/rto"
OPT_OUT = "/v1/shipments/{awb}/opt-out"
PINCODE = "/v1/pincodes/{pincode}"
WEBHOOKS = "/v1/webhooks"

# The sandbox gives every parcel it creates this one number, whoever the customer is.
# A STOP from it speaks for that parcel only, or one test customer would silence all the others.
SANDBOX_PHONE = "9167021521"
