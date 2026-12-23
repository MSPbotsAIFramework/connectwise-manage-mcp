# Empty answer to an old write

`CWClient.request` now treats a 2xx with an empty or `null` body to POST/PATCH/PUT as an unknown outcome
("may already have been carried out, check first", `retryable: false`) instead of success. DELETE 204 stays success; an empty 200 is unknown.
