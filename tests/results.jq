# Only the native discovery, run and summary events. No plan interpretation.
[.[] | .test_abstract? // empty] as $discovery |
[$discovery[0] | to_entries[] | .key as $path | .value[] | [$path, .]] as $expected |
[.[] | .test_run? // empty] as $runs |
if ($discovery | length) == 1 and ($discovery[0] | keys) == $suites and
   all($discovery[0][]; type == "array" and length > 0) and
   ($expected | length) > 0 and ($expected | unique | length) == ($expected | length) and
   all($runs[]; .status == "pass") and ($runs | map([.path,.run]) | sort) == ($expected | sort) and
   [.[] | .test_summary? // empty] == [{status:"pass",passed:($expected|length),failed:0,errored:0,skipped:0}]
then .[] else error("Expected all discovered OpenTofu cases and one complete passing summary") end
