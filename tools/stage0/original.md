Use name[n](xs: [n]u32) -> r: u32 for a signature. Omit [n] when
there are no size parameters. The type annotation is optional for both immutable
and mutable bindings. Without an annotation the value determines the type.
Immutable: x := e or x: u32 := e
Mutable: var x := e or var x: u32 := e
Assign with x = e and exit with ret e.
End simple statements with a newline or closing brace. No semicolons.
A case arm ends at the newline. No commas between arms.

    value(x: ?u32) -> r: u32
      post x is none => r == 0
      post x is some(v) => r == v
    {
      case x {
        none: 0
        some(v): v
      }
    }

Use if c { a } else { b } for a value, or if c { ret a } for an exit.
