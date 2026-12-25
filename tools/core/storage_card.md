# DAJ persistence rules, edition 1

A mapping selects a transactional capability with a single model row
and a verified unkeyed atomic operation returning a checked u32 version.
Use lowercase names as shown. Whitespace and line breaks are free.
The exact grammar uses placeholders in capitals here.

~~~text
persist CAP.ROWS via OP(CREATE_FLAG, EXPECTED_VERSION) {
  table DATA key ID stamp TIME;
  column FIELD = SQL_COLUMN;
  version VERSION_FIELD = SQL_COLUMN;
  frozen FIELD = DOCUMENT_COLUMN.FIELD from INPUT;
  requests REQUEST_TABLE;
  audit EVENT_TABLE;
}
~~~

- CAP is the capitalised capability type. ROWS is its model table.
  OP is the entry name. Inside parentheses give just the bool mode
  parameter and the u32 expected version parameter by name.
- Cover every model field in changes exactly once. Ordinary column
  lines can repeat for different fields. Give exactly one version and
  one frozen field. Only the document can store a u64. On the right
  of frozen, name the physical JSON column and repeat the field name
  after the dot. INPUT supplies the initial value at creation.
- Keep all physical data columns distinct, including key, stamp and
  document. The three table names must be distinct. No raw SQL,
  predicates, field types, strings, explicit read or write lists.
- A successful create needs version zero. An update must match the
  positive stored version. The contract must imply those facts,
  the next version and matching return value, and the initial and
  preserved frozen value. A body that happens to behave well cannot
  compensate for a weaker contract.
- Updates select by key and expected version. Only ordinary columns
  and the version may be updated. A fresh write inserts a request
  and audit event, then reads the three records back. A matching
  replay reads the saved reply and writes nothing.
