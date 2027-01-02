#include <node_api.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

extern bool omnigent_mount_browser(void *view, const char *host_path, const char *initial_url);

static char *copy_string(napi_env env, napi_value value) {
  size_t length = 0;
  if (napi_get_value_string_utf8(env, value, NULL, 0, &length) != napi_ok) return NULL;
  char *text = malloc(length + 1);
  if (text && napi_get_value_string_utf8(env, value, text, length + 1, &length) != napi_ok) {
    free(text);
    return NULL;
  }
  return text;
}

static napi_value mount_browser(napi_env env, napi_callback_info info) {
  size_t argc = 3, buffer_size = 0;
  napi_value args[3];
  void *buffer = NULL, *view = NULL;
  if (!pthread_main_np() || napi_get_cb_info(env, info, &argc, args, NULL, NULL) != napi_ok ||
      argc != 3 || napi_get_buffer_info(env, args[0], &buffer, &buffer_size) != napi_ok ||
      buffer_size != sizeof(view)) {
    napi_throw_type_error(env, NULL, "Expected a native window handle, host path and initial URL on the main thread");
    return NULL;
  }
  memcpy(&view, buffer, sizeof(view));
  char *path = copy_string(env, args[1]);
  char *url = copy_string(env, args[2]);
  const bool mounted = view && path && url && omnigent_mount_browser(view, path, url);
  free(url);
  free(path);
  if (!mounted) napi_throw_error(env, NULL, "Could not mount the browser in the Electron window");
  return NULL;
}

NAPI_MODULE_INIT() {
  napi_property_descriptor property = {.utf8name = "mount", .method = mount_browser};
  if (napi_define_properties(env, exports, 1, &property) != napi_ok) return NULL;
  return exports;
}
