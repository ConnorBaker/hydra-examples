# Zone labels exercise the static inventory checks, not physical AZ loss.
{
  control = {
    role = "control";
    az = "zone-1";
  };
  peer = {
    role = "control";
    az = "zone-2";
  };
  evaluator1 = {
    role = "evaluator";
    lane = "a";
    az = "zone-1";
  };
  evaluator2 = {
    role = "evaluator";
    lane = "b";
    az = "zone-2";
  };
  worker1 = {
    role = "worker";
    slot = "worker-a";
    az = "zone-1";
  };
  worker2 = {
    role = "worker";
    slot = "worker-b";
    az = "zone-2";
  };
}
