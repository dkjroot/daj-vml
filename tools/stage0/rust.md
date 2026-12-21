Use fn name[n](xs: [n]u32) -> r: u32 for a signature. Omit [n] when
there are no size parameters. The type annotation is optional for both immutable
and mutable bindings. Without an annotation the value determines the type.
Immutable: let x = e; or let x: u32 = e;
Mutable: let mut x = e; or let mut x: u32 = e;
Assign with x = e; and exit with return e;.
End simple statements with a semicolon. No semicolon after a block,
a clause, a signature or the final value. A match arm ends with a comma.

    fn value(x: ?u32) -> r: u32
      post x is none => r == 0
      post x is some(v) => r == v
    {
      match x {
        none => 0,
        some(v) => v,
      }
    }

Use if c { a } else { b } for a value, or if c { return a; } for an exit.
