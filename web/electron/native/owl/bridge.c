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

extern void *omnigent_pane_create(void *, const char *, uint16_t, const char *, const char *,
                                  void *, void (*)(void *, const char *));
extern void omnigent_pane_perform(void *, const char *);
extern void omnigent_pane_close(void *);
extern void omnigent_pane_stop_session(uint16_t);

typedef struct {
  void *pane;
  napi_threadsafe_function events;
} pane_handle;

static void deliver(napi_env env, napi_value callback, void *context, void *data) {
  (void)context;
  if (env && callback) {
    napi_value message, receiver;
    if (napi_create_string_utf8(env, data, NAPI_AUTO_LENGTH, &message) == napi_ok &&
        napi_get_undefined(env, &receiver) == napi_ok) {
      napi_call_function(env, receiver, callback, 1, &message, NULL);
    }
  }
  free(data);
}

static void queue_event(void *context, const char *text) {
  pane_handle *handle = context;
  char *copy = strdup(text);
  if (copy && napi_call_threadsafe_function(handle->events, copy, napi_tsfn_nonblocking) != napi_ok) {
    free(copy);
  }
}

static void release_pane(pane_handle *handle) {
  if (handle->pane) omnigent_pane_close(handle->pane);
  handle->pane = NULL;
  if (handle->events) napi_release_threadsafe_function(handle->events, napi_tsfn_release);
  handle->events = NULL;
}

static void finalize_pane(napi_env env, void *data, void *hint) {
  (void)env;
  (void)hint;
  release_pane(data);
  free(data);
}

static napi_value create_pane(napi_env env, napi_callback_info info) {
  size_t count = 6, length = 0;
  napi_value args[6], name, result;
  void *buffer = NULL, *view = NULL;
  uint32_t port = 0;
  if (!pthread_main_np() || napi_get_cb_info(env, info, &count, args, NULL, NULL) != napi_ok ||
      count != 6 || napi_get_buffer_info(env, args[0], &buffer, &length) != napi_ok ||
      length != sizeof(view) || napi_get_value_uint32(env, args[2], &port) != napi_ok ||
      port == 0 || port > UINT16_MAX) {
    napi_throw_type_error(env, NULL, "Invalid browser tab arguments");
    return NULL;
  }
  memcpy(&view, buffer, sizeof(view));
  char *host = copy_string(env, args[1]), *password = copy_string(env, args[3]);
  char *partition = copy_string(env, args[4]);
  pane_handle *handle = calloc(1, sizeof(*handle));
  if (view && host && password && partition && handle &&
      napi_create_string_utf8(env, "Omnigent browser tab", NAPI_AUTO_LENGTH, &name) == napi_ok &&
      napi_create_threadsafe_function(env, args[5], NULL, name, 0, 1, NULL, NULL, NULL, deliver,
                                      &handle->events) == napi_ok) {
    napi_unref_threadsafe_function(env, handle->events);
    handle->pane = omnigent_pane_create(view, host, (uint16_t)port, password, partition, handle, queue_event);
  }
  free(partition);
  free(password);
  free(host);
  if (!handle || !handle->pane ||
      napi_create_external(env, handle, finalize_pane, NULL, &result) != napi_ok) {
    if (handle) finalize_pane(env, handle, NULL);
    napi_throw_error(env, NULL, "Could not create a native browser tab");
    return NULL;
  }
  return result;
}

static napi_value pane_command(napi_env env, napi_callback_info info) {
  size_t count = 2;
  napi_value args[2];
  void *data = NULL;
  if (!pthread_main_np() || napi_get_cb_info(env, info, &count, args, NULL, NULL) != napi_ok ||
      count == 0 || napi_get_value_external(env, args[0], &data) != napi_ok || !data) {
    napi_throw_type_error(env, NULL, "Expected a native browser tab");
    return NULL;
  }
  pane_handle *handle = data;
  if (count == 1) release_pane(handle);
  else if (handle->pane) {
    char *json = copy_string(env, args[1]);
    if (!json) {
      napi_throw_type_error(env, NULL, "Expected a tab command");
      return NULL;
    }
    omnigent_pane_perform(handle->pane, json);
    free(json);
  }
  return NULL;
}

extern bool omnigent_pane_has_focus(void *);
static napi_value pane_focused(napi_env env, napi_callback_info info) {
  napi_value arg, result;
  size_t count = 1;
  void *data = NULL;
  bool focused = false;
  if (pthread_main_np() && napi_get_cb_info(env, info, &count, &arg, NULL, NULL) == napi_ok &&
      count == 1 && napi_get_value_external(env, arg, &data) == napi_ok && data) {
    pane_handle *handle = data;
    focused = handle->pane && omnigent_pane_has_focus(handle->pane);
  }
  napi_get_boolean(env, focused, &result);
  return result;
}

static napi_value stop_session(napi_env env, napi_callback_info info) {
  size_t count = 1;
  napi_value arg;
  uint32_t port = 0;
  if (pthread_main_np() && napi_get_cb_info(env, info, &count, &arg, NULL, NULL) == napi_ok &&
      count == 1 && napi_get_value_uint32(env, arg, &port) == napi_ok && port <= UINT16_MAX) {
    omnigent_pane_stop_session((uint16_t)port);
  }
  return NULL;
}

NAPI_MODULE_INIT() {
  napi_property_descriptor properties[] = {
    {.utf8name = "mount", .method = mount_browser},
    {.utf8name = "createPane", .method = create_pane},
    {.utf8name = "paneCommand", .method = pane_command},
    {.utf8name = "paneFocused", .method = pane_focused},
    {.utf8name = "stopSession", .method = stop_session},
  };
  if (napi_define_properties(env, exports, sizeof(properties)/sizeof(properties[0]), properties) != napi_ok) return NULL;
  return exports;
}
