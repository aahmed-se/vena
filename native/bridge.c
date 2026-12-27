// CPython owns all Python references. The only object shared with the asyncio
// thread is the completion list. Both sides access it with the GIL held.
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <errno.h>
#include <sys/socket.h>
#include "vena.h"

#if PY_VERSION_HEX < 0x030F0000
#error "Vena requires Python 3.15 or newer"
#endif

typedef struct {
    PyObject *handlers, *submit, *done;  // borrowed for the duration of run()
    const uint8_t *modes;              // one byte per handler
    PyObject *reply;                   // owned until vena_discard()
    PyThreadState *saved;
    uint64_t pending;
    int wake;
} Context;

static inline Context *context(uint64_t id) {
    return (Context *)(uintptr_t)id;
}

static void attach(Context *c) {
    if (c->saved) {
        PyEval_RestoreThread(c->saved);
        c->saved = NULL;
    }
}

void vena_before_wait(uint64_t id) {
    context(id)->saved = PyEval_SaveThread();
}

int32_t vena_after_wait(uint64_t id) {
    Context *c = context(id);
    char buf[1024];
    int stop = 0;
    // The socket carries only notifications. Completions live in c->done.
    for (;;) {
        ssize_t n = recv(c->wake, buf, sizeof buf, MSG_DONTWAIT);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
        if (n <= 0 || memchr(buf, 's', n)) { stop = 1; break; }
    }
    attach(c);
    return stop;
}

void vena_report(uint64_t id, const uint8_t *msg, size_t n) {
    attach(context(id));  // wait itself may have failed
    PyObject *text = PyUnicode_DecodeUTF8((const char *)msg, n, "replace");
    if (text) {
        PyErr_SetObject(PyExc_RuntimeError, text);
        Py_DECREF(text);
    }
}

static PyObject *bytes(const uint8_t *p, size_t n) {
    return PyBytes_FromStringAndSize((const char *)p, (Py_ssize_t)n);
}

static PyObject *params(const uint8_t *raw, size_t n, const uint32_t *spans, size_t count) {
    if (count % 2 || count > 32) return PyErr_Format(PyExc_ValueError, "Invalid captures");
    PyObject *values = PyTuple_New(count / 2);
    if (!values) return NULL;
    for (size_t i = 0; i < count; i += 2) {
        size_t off = spans[i], len = spans[i + 1];
        if (off > n || len > n - off) {
            Py_DECREF(values);
            return PyErr_Format(PyExc_ValueError, "Invalid capture span");
        }
        PyObject *value = bytes(raw + off, len);
        if (!value) { Py_DECREF(values); return NULL; }
        PyTuple_SET_ITEM(values, i / 2, value);
    }
    return values;
}

int32_t vena_invoke(uint64_t id, uint32_t route, uint64_t token,
                    const uint8_t *raw, size_t n, const uint32_t *spans, size_t count,
                    const uint8_t *query, size_t qn, const uint8_t *headers, size_t hn,
                    const uint8_t *body, size_t bn, const uint8_t *method, size_t mn,
                    const uint8_t *path, size_t pn) {
    Context *c = context(id);
    if (route >= PyTuple_GET_SIZE(c->handlers)) return 0;
    PyObject *fn = PyTuple_GET_ITEM(c->handlers, route);
    // 0 = no arguments, 1 = captures/query, 2 = JSON body, 3 = request.
    // Skip allocations and copies for fields this handler never reads.
    uint8_t mode = c->modes[route];
    PyObject *result = NULL;
    if (mode == 0) {
        result = PyObject_CallNoArgs(fn);
    } else {
        PyObject *args[] = {
            params(raw, n, spans, count), bytes(query, qn),
            mode >= 2 ? bytes(headers, hn) : Py_NewRef(Py_None),
            mode >= 2 ? bytes(body, bn) : Py_NewRef(Py_None),
            mode >= 3 ? bytes(method, mn) : Py_NewRef(Py_None),
            mode >= 3 ? bytes(path, pn) : Py_NewRef(Py_None)
        };
        if (!PyErr_Occurred()) result = PyObject_Vectorcall(fn, args, 6, NULL);
        for (size_t i = 0; i < 6; i++) Py_XDECREF(args[i]);
    }
    if (!result) goto error;
    if (token == 0) {
        c->reply = result;
    } else {
        PyObject *key = PyLong_FromUnsignedLongLong(token);
        PyObject *ok = key ? PyObject_CallFunctionObjArgs(c->submit, key, result, NULL) : NULL;
        Py_XDECREF(key);
        Py_DECREF(result);
        if (!ok) goto error;
        Py_DECREF(ok);
        c->pending++;
    }
    return 1;
error:
    PyErr_WriteUnraisable(fn);
    return 0;
}

uint64_t vena_pending(uint64_t id) { return context(id)->pending; }

uint64_t vena_completed(uint64_t id) {
    Context *c = context(id);
    while (PyList_GET_SIZE(c->done)) {
        Py_ssize_t i = PyList_GET_SIZE(c->done) - 1;
        PyObject *pair = PyList_GetItemRef(c->done, i);
        if (!pair || PySequence_DelItem(c->done, i) < 0) {
            Py_XDECREF(pair);
            PyErr_WriteUnraisable(c->done);
            return 0;
        }
        if (c->pending && PyTuple_Check(pair) && PyTuple_GET_SIZE(pair) == 2) {
            uint64_t token = PyLong_AsUnsignedLongLong(PyTuple_GET_ITEM(pair, 0));
            if (token && !PyErr_Occurred()) {
                c->reply = Py_NewRef(PyTuple_GET_ITEM(pair, 1));
                c->pending--;
                Py_DECREF(pair);
                return token;
            }
            PyErr_Clear();
        }
        Py_DECREF(pair);
    }
    return 0;
}

// Wire reply = (status, body, media_type, header_lines). Blood allocates the
// destination buffers and copies each field before releasing the Python tuple.
uint64_t vena_size(uint64_t id, uint32_t field) {
    PyObject *r = context(id)->reply;
    if (!r || !PyTuple_CheckExact(r) || PyTuple_GET_SIZE(r) != 4 || field > 3) return 0;
    if (field) {
        PyObject *part = PyTuple_GET_ITEM(r, field);
        return PyBytes_CheckExact(part) ? (uint64_t)PyBytes_GET_SIZE(part) : 0;
    }
    if (!PyLong_CheckExact(PyTuple_GET_ITEM(r, 0))) return 0;
    long status = PyLong_AsLong(PyTuple_GET_ITEM(r, 0));
    if (PyErr_Occurred()) { PyErr_Clear(); return 0; }
    return status;
}

void vena_copy(uint64_t id, uint32_t field, uint8_t *dst, size_t n) {
    if (!field || !n || vena_size(id, field) != n) return;
    memcpy(dst, PyBytes_AS_STRING(PyTuple_GET_ITEM(context(id)->reply, field)), n);
}

void vena_discard(uint64_t id) { Py_CLEAR(context(id)->reply); }

static PyObject *run(PyObject *self, PyObject *args) {
    Context c = {0};
    const char *spec;
    Py_ssize_t n, modes_len;
    const char *modes;
    int fd;
    unsigned int slots, max_body, concurrency, drain_ms;
    if (!PyArg_ParseTuple(args, "iiy#O!y#OO!IIII", &fd, &c.wake, &spec, &n,
                          &PyTuple_Type, &c.handlers, &modes, &modes_len, &c.submit, &PyList_Type, &c.done,
                          &slots, &max_body, &concurrency, &drain_ms)) return NULL;
    if (modes_len != PyTuple_GET_SIZE(c.handlers))
        return PyErr_Format(PyExc_ValueError, "Handler and mode counts differ");
    c.modes = (const uint8_t *)modes;
    if (!slots || slots > 65536 || !concurrency || fd < 0 || c.wake < 0 || fd == c.wake)
        return PyErr_Format(PyExc_ValueError, "Invalid reactor configuration");
    if (blood_thread_enter() != 0)
        return PyErr_Format(PyExc_RuntimeError, "Blood thread registration failed");
    int rc = vena_run((uintptr_t)&c, fd, c.wake, (const uint8_t *)spec, n,
                      slots, max_body, concurrency, drain_ms);
    int trap = blood_last_trap_code();
    attach(&c);
    Py_XDECREF(c.reply);
    if (trap) PyErr_Format(PyExc_RuntimeError, "Blood trap %d: %s", trap, blood_last_trap_msg());
    blood_thread_leave();
    if (PyErr_Occurred()) return NULL;
    if (rc != 1) return PyErr_Format(PyExc_RuntimeError, "Reactor exited with code %d", rc);
    Py_RETURN_NONE;
}

static PyMethodDef methods[] = {
    {"run", run, METH_VARARGS, "Serve a listening socket with Blood's HTTP reactor."},
    {NULL, NULL, 0, NULL}
};
static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_native", NULL, 0, methods
};
PyMODINIT_FUNC PyInit__native(void) { return PyModule_Create(&module); }
