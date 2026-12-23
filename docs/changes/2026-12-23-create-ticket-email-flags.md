# 2026-12-23 Choose whether a new ticket e-mails the contact

`cw_create_ticket` could not control ConnectWise's automatic e-mails, so a ticket created by an unattended
agent followed the service board's default and could e-mail the customer contact.

- New optional parameters `automaticEmailContactFlag` and `automaticEmailCcFlag` (booleans), sent under the
  same names in `POST /service/tickets`. Omitting them sends the same request as before: the board decides.
- Checked on a ConnectWise sandbox board whose default is to e-mail the contact: omitted, the created ticket
  has `automaticEmailContactFlag: true`; with `false` it has `false`, both in the response and on re-read.
- The flags cover the ticket's own automatic e-mails. E-mails from the MSP's workflow rules are separate.
- No renamed or removed parameter, no new required parameter.
