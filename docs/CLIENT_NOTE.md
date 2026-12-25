# Note to Ritu Malhotra, Head of Last-Mile Operations, Dellivery

NDR rescue desk pilot, updated 25 Dec 2026

## 1. What you can use on Monday

Open **https://ndr-rescue-desk.onrender.com/desk**. For now it holds sample data only.

Your team sees every chat in one list, with the time left before the 09:00 courier run. Click a row to read the conversation and its history. Press **Take over** and the bot stays quiet for 15 minutes while your agent replies or books an action.

## 2. How it did on your data

| Test | Result |
|---|---|
| Your 300 sample conversations | 300 correct, in all four languages |
| 300 reworded versions | 300 correct |
| 40 attempts to trick it | 40 handled safely, with no wrong bookings and no promises |
| Your 2,000 failed deliveries, with a test system failing or losing about 1 reply in 3 | 1,215 of 1,216 actions booked, none twice; 1 went to the desk |

Please don't read the first row as a forecast. We tuned the system on those samples. On 84 harder messages it got 37 right with fixed rules alone, and 82 to 84 with the AI model helping. Real customers will find phrasings we have not seen, and those chats go to your team.

The 2,000-delivery test ran on our copy of your TMS, not the real sandbox.

## 3. Rules it cannot break

- One courier visit per shipment. A customer can move a booked slot once, and the new slot replaces the old one. After that, changes go to your team. A retry can never book a second visit.
- Re-attempts from today to 3 days ahead, never on a Sunday.
- The pincode is checked with your TMS before an address changes.
- One reminder, then the chat comes to your desk.
- STOP ends all messages to that phone number for good.
- No refund, discount or free-delivery promise, from the bot or from your staff.
- Names, phone numbers and addresses are masked before any text goes to the AI model.

## 4. Protection against fraud

Messages carry no links. They name the brand, item, amount and last 4 digits of the tracking number, so customers can tell they are real.

If someone moves a parcel to another region, we ask for the last 4 digits of the registered phone number. A second address change always goes to your desk.

## 5. Cost per rescued shipment

One chat costs **under INR 1**: 2 or 3 WhatsApp messages at INR 0.145 each, plus the AI model at list price.

The cost **per rescue** is higher, because we also pay for messages to customers who never reply. The desk showed **INR 7.79** on 25 December, against your limit of INR 10. That comes from only 4 rescues on sample data, so expect it to move. It falls as more customers reply. The pilot itself runs on free tiers.

## 6. What we did not do

- Send real WhatsApp messages or make real phone calls. The voice call rings on the customer's chat page.
- Set different permissions for different staff. Each agent can have a login, but every login can do the same things.
- Delete old chats automatically.
- Prove the drop in RTO. That needs a live pilot with real brands.

## 7. What we need from you

1. A WhatsApp Business number and approved message templates.
2. A higher TMS limit than 30 requests a minute, or a way to send updates in batches.
3. Legal's decision on how long to keep chats. We suggest 30 days.
4. The brands to start with.
5. A Hindi and a Tamil speaker from Fatima's team to read our messages before launch.

## 8. If something fails

- **The TMS goes down:** bookings wait and retry up to 6 times. If one still isn't confirmed, your team gets it.
- **The AI model goes down:** fixed rules handle the common replies, and your team gets the unclear ones.
- **You want the AI off:** one setting (`LLM_PROVIDER=off`) stops all model calls.
