# Revision 2 layout example

Keep both pairs of braces. After the last postcondition start the
function body with a line containing only `{`. Write the atomic block
inside it. Close the atomic block and then close the function.

~~~daj
@atomic(s)
fn reset(s: &Shelf) -> r: bool
  changes s.books[0].pages, s.audit
  post r and s.books[0].pages == 0
{
  atomic &s {
    s.books[0].pages = 0;
    true
  }
}
~~~
