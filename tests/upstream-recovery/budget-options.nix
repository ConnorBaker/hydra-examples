# One fresh PostgreSQL fixture per observation. Reject combinations that
# would silently skip a control (in particular, an unpooled full trial).
{
  case ? "trial",
  lane ? "a",
  size ? null,
  pooled ? true,
  strict ? false,
}:
assert builtins.elem case [
  "trial"
  "roster"
  "backlog"
  "receiver"
];
assert builtins.elem lane [
  "a"
  "b"
];
assert builtins.isBool pooled && builtins.isBool strict;
assert
  pooled
  || builtins.elem case [
    "roster"
    "receiver"
  ];
assert
  if case == "roster" then
    builtins.isInt size
    && builtins.elem size [
      2
      3
      4
    ]
  else
    size == null;
{
  inherit
    case
    lane
    size
    pooled
    strict
    ;
}
