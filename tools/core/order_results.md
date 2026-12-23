## Checked containers, edition 2

The ! applies to the entire return type. Every successful path of a
function returning T ! E ends in ok(a T value), even when T is a
container. There is no implicit success conversion. Never bind the
result name from the declaration in the body.

- [n]u32 ! Problem means one checked array. Wrap the whole array in ok.
  The gen expression itself yields [n]u32. Its individual elements
  must be plain u32 values. Use try on a checked helper call inside
  the element expression. Do not wrap individual elements in ok.
- ?u32 ! Problem means one checked option. Success with absence is
  ok(none). Success with a value is ok(some(value)). Use an explicit
  option type for a local that starts absent, e.g. let x: ?u32 = none;
- Cents ! Problem means one checked amount. Wrap the final amount in
  ok even if all the preceding helper calls already used try.
