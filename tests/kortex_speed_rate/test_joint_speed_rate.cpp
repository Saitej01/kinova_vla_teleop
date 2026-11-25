// Measures how fast the Gen3 Lite accepts high-level joint velocity commands
// (Base.SendJointSpeedsCommand, single-level servoing), with and without a gripper
// command in the same loop (as the ROS driver does in twist mode).
//
// Standalone: talks to the arm directly over the Kortex API. STOP the ROS driver first.
//
//   ./test_joint_speed_rate --ip 192.168.3.11 --mode zero
//   ./test_joint_speed_rate --ip 192.168.3.11 --mode zero_gripper
//   ./test_joint_speed_rate --ip 192.168.3.11 --mode jog --speed 5
//
// Modes:
//   zero          send zero joint speeds as fast as possible (arm does not move)
//   zero_gripper  same + a gripper command (current gripper position) every cycle
//   jog           joint 6 only: +speed deg/s for --jog-secs, then -speed for --jog-secs
//                 (returns to the start angle), measuring the call rate while moving
//
// Ctrl+C at any time sends Stop to the arm.

#include <algorithm>
#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>
#include <vector>

#include "BaseClientRpc.h"
#include "KDetailedException.h"
#include "RouterClient.h"
#include "SessionManager.h"
#include "TransportClientTcp.h"

namespace k_api = Kinova::Api;
using Clock = std::chrono::steady_clock;

static std::atomic<bool> g_stop{false};
static void on_sigint(int) { g_stop = true; }

struct Stats
{
  std::vector<double> ms;
  void add(Clock::time_point a, Clock::time_point b)
  {
    ms.push_back(std::chrono::duration<double, std::milli>(b - a).count());
  }
  void print(const char * name) const
  {
    if (ms.empty())
    {
      std::printf("  %-22s no calls\n", name);
      return;
    }
    std::vector<double> s = ms;
    std::sort(s.begin(), s.end());
    auto pct = [&](double p) { return s[std::min(s.size() - 1, size_t(p / 100.0 * s.size()))]; };
    std::printf(
      "  %-22s n=%zu  median %.2f ms  p99 %.2f ms  max %.2f ms\n", name, s.size(), pct(50),
      pct(99), s.back());
  }
};

struct Args
{
  std::string ip = "192.168.3.11";
  std::string mode = "zero";
  std::string user = "admin";
  std::string pass = "admin";
  double secs = 10.0;
  double speed = 5.0;     // deg/s, jog only
  double jog_secs = 2.0;  // per direction
};

static void usage()
{
  std::printf(
    "usage: test_joint_speed_rate [--ip IP] [--mode zero|zero_gripper|jog] [--secs S]\n"
    "                             [--speed DEG_S (jog, max 10)] [--jog-secs S (jog, max 3)]\n"
    "                             [--user U] [--pass P]\n");
}

static bool parse(int argc, char ** argv, Args & a)
{
  for (int i = 1; i < argc; ++i)
  {
    std::string k = argv[i];
    auto next = [&]() -> const char * { return (i + 1 < argc) ? argv[++i] : nullptr; };
    const char * v = nullptr;
    if (k == "-h" || k == "--help") return false;
    if (!(v = next())) return false;
    if (k == "--ip") a.ip = v;
    else if (k == "--mode") a.mode = v;
    else if (k == "--secs") a.secs = std::atof(v);
    else if (k == "--speed") a.speed = std::atof(v);
    else if (k == "--jog-secs") a.jog_secs = std::atof(v);
    else if (k == "--user") a.user = v;
    else if (k == "--pass") a.pass = v;
    else return false;
  }
  if (a.mode != "zero" && a.mode != "zero_gripper" && a.mode != "jog") return false;
  // safety caps for the jog test
  a.speed = std::clamp(std::abs(a.speed), 0.5, 10.0);
  a.jog_secs = std::clamp(a.jog_secs, 0.5, 3.0);
  return true;
}

int main(int argc, char ** argv)
{
  Args a;
  if (!parse(argc, argv, a))
  {
    usage();
    return 2;
  }
  std::signal(SIGINT, on_sigint);

  auto err_cb = [](k_api::KError err) {
    std::printf("_________ callback error _________ %s\n", err.toString().c_str());
  };
  k_api::TransportClientTcp transport;
  k_api::RouterClient router(&transport, err_cb);
  if (!transport.connect(a.ip, 10000))
  {
    std::printf("cannot connect to %s:10000 (ping it; is the ROS driver stopped?)\n", a.ip.c_str());
    return 1;
  }
  k_api::SessionManager session(&router);
  auto info = k_api::Session::CreateSessionInfo();
  info.set_username(a.user);
  info.set_password(a.pass);
  info.set_session_inactivity_timeout(60000);
  info.set_connection_inactivity_timeout(2000);
  session.CreateSession(info);
  k_api::Base::BaseClient base(&router);

  int rc = 0;
  try
  {
    auto state = base.GetArmState().active_state();
    if (state == k_api::Common::ARMSTATE_IN_FAULT)
    {
      std::printf("arm is IN FAULT: clear it (web app) and retry\n");
      throw 1;
    }
    k_api::Base::ServoingModeInformation sm;
    sm.set_servoing_mode(k_api::Base::SINGLE_LEVEL_SERVOING);
    base.SetServoingMode(sm);
    std::this_thread::sleep_for(std::chrono::milliseconds(300));

    const int n_act = static_cast<int>(base.GetActuatorCount().count());
    std::printf("connected to %s, %d actuators, mode=%s\n", a.ip.c_str(), n_act, a.mode.c_str());

    // current gripper position (0..1), re-sent every cycle in zero_gripper mode
    k_api::Base::GripperRequest greq;
    greq.set_mode(k_api::Base::GRIPPER_POSITION);
    float grip_pos = 0.0f;
    if (a.mode == "zero_gripper")
    {
      auto g = base.GetMeasuredGripperMovement(greq);
      if (g.finger_size() > 0) grip_pos = g.finger(0).value();
      std::printf("gripper position %.3f (will be held)\n", grip_pos);
    }
    k_api::Base::GripperCommand gcmd;
    gcmd.set_mode(k_api::Base::GRIPPER_POSITION);
    auto * finger = gcmd.mutable_gripper()->add_finger();
    finger->set_finger_identifier(1);
    finger->set_value(grip_pos);

    k_api::Base::JointSpeeds js;
    for (int i = 0; i < n_act; ++i)
    {
      auto * j = js.add_joint_speeds();
      j->set_joint_identifier(i);
      j->set_value(0.0f);
      j->set_duration(0);
    }

    double j6_start = 0.0;
    if (a.mode == "jog")
    {
      j6_start = base.GetMeasuredJointAngles().joint_angles(n_act - 1).value();
      std::printf(
        "jog joint %d: +%.1f deg/s for %.1f s, then back. start angle %.2f deg\n", n_act,
        a.speed, a.jog_secs, j6_start);
    }

    Stats st_speed, st_grip, st_cycle;
    const double total = (a.mode == "jog") ? 2.0 * a.jog_secs : a.secs;
    std::printf("running %.1f s ... (Ctrl+C = stop)\n", total);
    const auto t0 = Clock::now();
    auto prev = t0;
    while (!g_stop)
    {
      const double t = std::chrono::duration<double>(Clock::now() - t0).count();
      if (t >= total) break;
      if (a.mode == "jog")
      {
        const float v = static_cast<float>(t < a.jog_secs ? a.speed : -a.speed);
        js.mutable_joint_speeds(n_act - 1)->set_value(v);
      }
      auto c0 = Clock::now();
      base.SendJointSpeedsCommand(js);
      auto c1 = Clock::now();
      st_speed.add(c0, c1);
      if (a.mode == "zero_gripper")
      {
        base.SendGripperCommand(gcmd);
        st_grip.add(c1, Clock::now());
      }
      auto now = Clock::now();
      if (now != prev && st_speed.ms.size() > 1) st_cycle.add(prev, now);
      prev = now;
    }
    const double dur = std::chrono::duration<double>(Clock::now() - t0).count();

    base.Stop();
    std::this_thread::sleep_for(std::chrono::milliseconds(300));

    std::printf("\nRESULT (%s, %.2f s)\n", a.mode.c_str(), dur);
    std::printf("  joint speed commands  %.1f Hz\n", st_speed.ms.size() / dur);
    st_speed.print("SendJointSpeeds call");
    if (a.mode == "zero_gripper") st_grip.print("SendGripper call");
    st_cycle.print("full cycle");
    if (a.mode == "jog")
    {
      const double j6_end = base.GetMeasuredJointAngles().joint_angles(n_act - 1).value();
      std::printf(
        "  joint %d angle: start %.2f, end %.2f deg (expected about equal)\n", n_act, j6_start,
        j6_end);
    }
    if (g_stop) std::printf("  (stopped early by Ctrl+C)\n");
  }
  catch (k_api::KDetailedException & ex)
  {
    std::printf("Kortex exception: %s\n", ex.what());
    std::printf(
      "sub-code: %s\n",
      k_api::SubErrorCodes_Name(k_api::SubErrorCodes(ex.getErrorInfo().getError().error_sub_code()))
        .c_str());
    rc = 1;
  }
  catch (...)
  {
    rc = 1;
  }

  try
  {
    base.Stop();
  }
  catch (...)
  {
  }
  session.CloseSession();
  router.SetActivationStatus(false);
  transport.disconnect();
  return rc;
}
