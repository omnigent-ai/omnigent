#include "OmnigentViewTestingBootstrap.h"

#include <TargetConditionals.h>

// Written in Swift, in OmnigentViewTesting.
#if TARGET_OS_OSX
extern void omnigent_view_testing_install_runner_loop_shield(void);
#endif

static int shield_requested = 0;

// A stop can arrive as a test's body returns, so the shield must be up before the first test.
// Only AppKit's window server events stop the runner's loop, so iOS needs none of this.
__attribute__((constructor)) static void omnigent_view_testing_bootstrap(void) {
#if TARGET_OS_OSX
  shield_requested = 1;
  omnigent_view_testing_install_runner_loop_shield();
#endif
}

int omnigent_view_testing_shield_requested(void) { return shield_requested; }
