# DAJ reservation trials, edition 1

The desk has a single transaction per command. On creation, reserve every
line from the product balance, in order. Repeated product keys use their
latest staged value. Equality is allowed. A shortage rejects the entire
command. On cancellation from received or packed, release all original
lines. Returning units above 4294967295 rejects the entire command. Packing
and dispatch never change stock. Dispatched and cancelled orders are
closed. Updates need the exact current version and increment it once.

Only a successful command binds the token and appends one audit event.
An identical retry returns the saved reply without doing any work, even
after later changes. A different request on a successful token fails.
Independent writers are serialised. A crash before commit loses the
whole change. A crash after commit preserves the whole change.

The following clause goes inside persist after frozen, before requests.
Replace each uppercase placeholder. No trailing semicolon after the brace.

~~~text
reserve TABLE key KEY_FIELD = KEY_COLUMN balance COUNT_COLUMN via ADJUST {
  each DOCUMENT.LIST as LINE_TYPE take QUANTITY_FIELD;
  release STAGE_FIELD = NUMBER via WORKFLOW(TARGET_INPUT);
}
~~~

KEY_FIELD and QUANTITY_FIELD are respectively the first and second
u32 fields of LINE_TYPE. DOCUMENT is the physical frozen JSON column.
STAGE_FIELD is the model field. Use the supplied checked adjustment and
workflow names. Write the target parameter of the order operation in
parentheses. The physical stock table is distinct from all other tables.
Key and count columns must differ. Each changed balance is written once,
guarded by its key and original amount. Every write is read back.
