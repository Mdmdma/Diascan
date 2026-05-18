// Diascan firmware — Arduino Uno + TMC2208 + NEMA 17.
//
// Implements the setup-time sub-protocol documented in
// src/diascan/transport/CLAUDE.md. ASCII, line-terminated by '\n'.
//
// SRAM is tight (2 KB on the Uno) — no String, no float math.
// Fixed-size char buffer for protocol parsing, atol() for ints.
//
// Two driver-config modes:
//   * Pin mode (default, MS1/MS2 hardwired) — works out of the box.
//   * UART mode (opt-in via `UART 1`) — software microstepping up to 1/256,
//     programmable RMS current, StealthChop/SpreadCycle selection.
//
// See firmware/CLAUDE.md for the UART wiring instructions.

#include <Arduino.h>
#include <AccelStepper.h>
#include <TMCStepper.h>

// ---- Pin map (see firmware/CLAUDE.md) ----
static constexpr uint8_t PIN_STEP     = 9;
static constexpr uint8_t PIN_DIR      = 8;
static constexpr uint8_t PIN_EN       = 7;   // TMC2208 enable is active LOW
static constexpr uint8_t PIN_MS1      = 5;
static constexpr uint8_t PIN_MS2      = 6;
static constexpr uint8_t PIN_LED      = 13;
static constexpr uint8_t PIN_HALL     = 2;   // reserved; unused for now
static constexpr uint8_t PIN_TMC_UART = 4;   // single-wire PDN_UART (via 1kΩ)

// ---- TMC2208 / driver tunables ----
static constexpr float R_SENSE        = 0.11f;  // SilentStepStick value
static constexpr uint8_t DRIVER_ADDR  = 0b00;

// ---- State ----
static AccelStepper stepper(AccelStepper::DRIVER, PIN_STEP, PIN_DIR);
static TMC2208Stepper driver(PIN_TMC_UART, PIN_TMC_UART, R_SENSE);

static char buf[48];
static uint8_t buf_len = 0;
static bool buf_overflow = false;   // set on overrun; current line is discarded
static long pending_id = -1;        // id of the in-flight STEP, or -1
static bool dir_reverse = false;    // logical reversal, applied at STEP time
static bool uart_mode  = false;     // when true, microstepping is driven over UART
static bool driver_ok  = false;     // last test_connection() == 0

// Lower bounds for the motion params. 0 would deadlock any pending STEP
// because AccelStepper's ramp stalls at 0 speed/accel — clamp instead.
static constexpr long MIN_SPEED = 1;
static constexpr long MIN_ACCEL = 1;

// ---- Helpers ----
static void reply_ok()                  { Serial.println(F("OK")); }
static void reply_ok_int(long v)        { Serial.print(F("OK ")); Serial.println(v); }
static void reply_err(const __FlashStringHelper* msg) {
  Serial.print(F("ERR ")); Serial.println(msg);
}

// TMC2208 MS1/MS2 mapping (pin mode):
//   MS1=L MS2=L → 1/8 (chip default)
//   MS1=H MS2=L → 1/2
//   MS1=L MS2=H → 1/4
//   MS1=H MS2=H → 1/16
static void apply_microstepping_pin(uint8_t mode) {
  uint8_t m1 = LOW, m2 = LOW;
  switch (mode) {
    case 2:  m1 = HIGH; m2 = LOW;  break;
    case 4:  m1 = LOW;  m2 = HIGH; break;
    case 8:  m1 = LOW;  m2 = LOW;  break;
    case 16: m1 = HIGH; m2 = HIGH; break;
    default: return;   // 32/64/128/256 are UART-only
  }
  digitalWrite(PIN_MS1, m1);
  digitalWrite(PIN_MS2, m2);
}

static bool apply_microstepping(uint16_t mode) {
  if (uart_mode) {
    // TMCStepper accepts 1, 2, 4, 8, 16, 32, 64, 128, 256.
    driver.microsteps(mode);
    return true;
  }
  if (mode == 2 || mode == 4 || mode == 8 || mode == 16) {
    apply_microstepping_pin((uint8_t)mode);
    return true;
  }
  return false;  // pin mode can't do 1, 32, 64, 128, 256
}

static void set_enabled(bool on) {
  digitalWrite(PIN_EN, on ? LOW : HIGH);   // TMC2208 EN is active LOW
  digitalWrite(PIN_LED, on ? HIGH : LOW);
}

static bool enable_uart_mode() {
  driver.begin();
  driver.toff(5);              // chopper on (required for any motion)
  driver.rms_current(500);     // safe default; host overrides via CUR
  driver.microsteps(16);
  driver.en_spreadCycle(false);  // false → StealthChop2 (quiet)
  driver.pwm_autoscale(true);
  driver.ihold(16);            // 50% idle hold current
  driver_ok = (driver.test_connection() == 0);
  return driver_ok;
}

static void disable_uart_mode() {
  driver_ok = false;
  // No teardown needed on the driver side; MS1/MS2 pins regain control.
  apply_microstepping_pin(16);
}

// Returns true if `s` starts with the C-string `prefix`.
static bool starts_with(const char* s, const char* prefix) {
  while (*prefix) {
    if (*s++ != *prefix++) return false;
  }
  return true;
}

static long parse_int_arg(const char* line, uint8_t head_len) {
  return atol(line + head_len);
}

static bool parse_step_args(const char* line, long& delta, long& id) {
  const char* p = line + 5;  // skip "STEP "
  delta = atol(p);
  while (*p && *p != ' ') ++p;
  if (!*p) return false;
  ++p;
  if (!*p) return false;
  id = atol(p);
  return true;
}

static void handle_line(char* line) {
  if (line[0] == 0) return;

  if (starts_with(line, "PING")) {
    Serial.println(F("OK PONG"));
    return;
  }
  if (starts_with(line, "POS?")) {
    // Report in the user frame: with dir_reverse on, the motor counter is
    // the mirror of what the user sees, so flip it. This makes
    // MOVE(POS?()) a no-op regardless of the reverse setting.
    long pos = stepper.currentPosition();
    reply_ok_int(dir_reverse ? -pos : pos);
    return;
  }
  if (starts_with(line, "ZERO")) {
    stepper.setCurrentPosition(0);
    reply_ok();
    return;
  }
  if (starts_with(line, "EN ")) {
    set_enabled(parse_int_arg(line, 3) != 0);
    reply_ok();
    return;
  }
  if (starts_with(line, "MS ")) {
    uint16_t mode = (uint16_t)parse_int_arg(line, 3);
    if (apply_microstepping(mode)) reply_ok();
    else reply_err(F("microstep needs UART mode"));
    return;
  }
  if (starts_with(line, "DIR ")) {
    dir_reverse = parse_int_arg(line, 4) != 0;
    reply_ok();
    return;
  }
  if (starts_with(line, "RT_SPD ")) {
    long v = parse_int_arg(line, 7);
    if (v < MIN_SPEED) v = MIN_SPEED;
    stepper.setMaxSpeed((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "RT_ACC ")) {
    long v = parse_int_arg(line, 7);
    if (v < MIN_ACCEL) v = MIN_ACCEL;
    stepper.setAcceleration((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "SPD ")) {
    long v = parse_int_arg(line, 4);
    if (v < MIN_SPEED) v = MIN_SPEED;
    stepper.setMaxSpeed((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "ACC ")) {
    long v = parse_int_arg(line, 4);
    if (v < MIN_ACCEL) v = MIN_ACCEL;
    stepper.setAcceleration((float)v);
    reply_ok();
    return;
  }
  if (starts_with(line, "UART ")) {
    bool want = parse_int_arg(line, 5) != 0;
    if (want && !uart_mode) {
      uart_mode = true;
      if (enable_uart_mode()) reply_ok();
      else { uart_mode = false; reply_err(F("UART probe failed")); }
    } else if (!want && uart_mode) {
      uart_mode = false;
      disable_uart_mode();
      reply_ok();
    } else {
      reply_ok();
    }
    return;
  }
  if (starts_with(line, "UART?")) {
    Serial.print(F("OK ")); Serial.println(uart_mode ? (driver_ok ? 1 : 2) : 0);
    // 0 = pin mode, 1 = UART up, 2 = UART requested but driver not responding
    return;
  }
  if (starts_with(line, "CUR ")) {
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    driver.rms_current((uint16_t)parse_int_arg(line, 4));
    reply_ok();
    return;
  }
  if (starts_with(line, "IHOLD ")) {
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    long pct = parse_int_arg(line, 6);
    if (pct < 0) pct = 0; if (pct > 100) pct = 100;
    driver.ihold((uint8_t)((pct * 31L) / 100));
    reply_ok();
    return;
  }
  if (starts_with(line, "STEALTH ")) {
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    driver.en_spreadCycle(parse_int_arg(line, 8) == 0);  // 1→stealth, 0→spread
    reply_ok();
    return;
  }
  if (starts_with(line, "DRV?")) {
    if (!uart_mode) { reply_err(F("UART mode off")); return; }
    uint32_t s = driver.DRV_STATUS();
    Serial.print(F("OK ")); Serial.println(s, HEX);
    return;
  }
  if (starts_with(line, "STEP ")) {
    long delta = 0, id = 0;
    if (!parse_step_args(line, delta, id)) {
      reply_err(F("STEP needs <delta> <id>"));
      return;
    }
    if (pending_id >= 0) {
      reply_err(F("STEP already in flight"));
      return;
    }
    if (dir_reverse) delta = -delta;
    pending_id = id;
    stepper.move(delta);
    return;
  }
  if (starts_with(line, "MOVE ")) {
    long target = parse_int_arg(line, 5);
    if (dir_reverse) target = -target;
    // Live target — used by the host-side jog wheel. Overrides any prior
    // STEP target. If a STEP was pending, it is silently abandoned (the
    // host is in jog mode and isn't waiting for the STEP ack).
    pending_id = -1;
    stepper.moveTo(target);
    reply_ok();
    return;
  }

  reply_err(F("unknown command"));
}

void setup() {
  pinMode(PIN_EN, OUTPUT);
  pinMode(PIN_MS1, OUTPUT);
  pinMode(PIN_MS2, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_HALL, INPUT_PULLUP);

  set_enabled(false);
  apply_microstepping_pin(16);

  stepper.setMaxSpeed(2000.0f);
  stepper.setAcceleration(4000.0f);

  Serial.begin(115200);
  // Prefix unsolicited boot/info lines with '#' so the host's reader
  // drops them rather than mistaking them for a command response.
  Serial.println(F("# READY"));
}

void loop() {
  // Drain serial; dispatch on '\n'. Overflowing lines are dropped wholesale
  // (vs. dispatching a truncated command + the tail as `unknown`) and we
  // reply ERR once the terminating '\n' arrives.
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (buf_overflow) {
        reply_err(F("line too long"));
        buf_overflow = false;
      } else {
        buf[buf_len] = 0;
        handle_line(buf);
      }
      buf_len = 0;
    } else if (buf_len >= sizeof(buf) - 1) {
      buf_overflow = true;  // discard until the next '\n'
    } else {
      buf[buf_len++] = c;
    }
  }

  stepper.run();
  if (pending_id >= 0 && stepper.distanceToGo() == 0) {
    Serial.print(F("OK ")); Serial.println(pending_id);
    pending_id = -1;
  }
}
