/*
 * content_enumeration.cpp
 * Copyright (C) 2012 Kovid Goyal <kovid at kovidgoyal.net>
 *
 * Distributed under terms of the GPL3 license.
 */

#include "global.h"

#include <dictobject.h>
#include <new>

namespace wpd {

// Amount of data read from the source stream at a time when writing files to the device
static const DWORD PUT_FILE_BLOCK_SIZE = 8 * 1024 * 1024;

static int
pump_waiting_messages() {
    UINT firstMsg = 0, lastMsg = 0;
    MSG msg;
    int result = 0;
    // Read all of the messages in this next loop,
    // removing each message as we read it.
    while (PeekMessage(&msg, NULL, firstMsg, lastMsg, PM_REMOVE)) {
        // If it's a quit message, we're out of here.
        if (msg.message == WM_QUIT) {
            result = 1;
            break;
        }
        // Otherwise, dispatch the message.
        DispatchMessage(&msg);
    } // End of PeekMessage while loop

    return result;
}

static IPortableDeviceKeyCollection *
create_filesystem_properties_collection(bool for_name_query = false) { // {{{
    CComPtr<IPortableDeviceKeyCollection> properties;
    HRESULT hr;

    Py_BEGIN_ALLOW_THREADS;
    hr = properties.CoCreateInstance(CLSID_PortableDeviceKeyCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;

    if (FAILED(hr)) {
        hresult_set_exc("Failed to create filesystem properties collection", hr);
        return NULL;
    }

#define ADDPROP(x)                                                                                \
    hr = properties->Add(x);                                                                      \
    if (FAILED(hr)) {                                                                             \
        hresult_set_exc("Failed to add property " #x " to filesystem properties collection", hr); \
        return NULL;                                                                              \
    }

    ADDPROP(WPD_OBJECT_CONTENT_TYPE);
    ADDPROP(WPD_OBJECT_ORIGINAL_FILE_NAME);
    if (!for_name_query) {
        ADDPROP(WPD_OBJECT_PARENT_ID);
        ADDPROP(WPD_OBJECT_PERSISTENT_UNIQUE_ID);
        ADDPROP(WPD_OBJECT_NAME);
        // ADDPROP(WPD_OBJECT_SYNC_ID);
        ADDPROP(WPD_OBJECT_ISSYSTEM);
        ADDPROP(WPD_OBJECT_ISHIDDEN);
        ADDPROP(WPD_OBJECT_CAN_DELETE);
        ADDPROP(WPD_OBJECT_SIZE);
        ADDPROP(WPD_OBJECT_DATE_CREATED);
        ADDPROP(WPD_OBJECT_DATE_MODIFIED);
    }
#undef ADDPROP

    return properties.Detach();

} // }}}

// Convert properties from COM to python {{{
static void
set_string_property(PyObject *dict, REFPROPERTYKEY key, const char *pykey, const CComPtr<IPortableDeviceValues> &properties) {
    HRESULT hr;
    com_wchar_raii property;
    hr = properties->GetStringValue(key, property.unsafe_address());
    if (SUCCEEDED(hr)) {
        pyobject_raii val(PyUnicode_FromWideChar(property.ptr(), -1));
        if (val)
            if (PyDict_SetItemString(dict, pykey, val.ptr()) != 0) PyErr_Clear();
    }
}

static void
set_bool_property(PyObject *dict, REFPROPERTYKEY key, const char *pykey, const CComPtr<IPortableDeviceValues> &properties) {
    BOOL ok = 0;
    HRESULT hr;

    hr = properties->GetBoolValue(key, &ok);
    if (SUCCEEDED(hr)) {
        if (PyDict_SetItemString(dict, pykey, (ok) ? Py_True : Py_False) != 0) PyErr_Clear();
    }
}

static void
set_size_property(PyObject *dict, REFPROPERTYKEY key, const char *pykey, const CComPtr<IPortableDeviceValues> &properties) {
    ULONGLONG val = 0;
    HRESULT hr;
    hr = properties->GetUnsignedLargeIntegerValue(key, &val);
    if (SUCCEEDED(hr)) {
        pyobject_raii pval(PyLong_FromUnsignedLongLong(val));
        if (pval) {
            if (PyDict_SetItemString(dict, pykey, pval.ptr()) != 0) PyErr_Clear();
        } else PyErr_Clear();
    }
}

static void
set_date_property(PyObject *dict, REFPROPERTYKEY key, const char *pykey, const CComPtr<IPortableDeviceValues> &properties) {
    prop_variant ts;
    if (SUCCEEDED(properties->GetValue(key, &ts))) {
        SYSTEMTIME st;
        if (ts.vt == VT_DATE && VariantTimeToSystemTime(ts.date, &st)) {
            const unsigned int microseconds = 1000 * st.wMilliseconds;
            pyobject_raii t(Py_BuildValue(
                "H H H H H H I",
                (unsigned short)st.wYear,
                (unsigned short)st.wMonth,
                (unsigned short)st.wDay,
                (unsigned short)st.wHour,
                (unsigned short)st.wMinute,
                (unsigned short)st.wSecond,
                microseconds));
            if (t)
                if (PyDict_SetItemString(dict, pykey, t.ptr()) != 0) PyErr_Clear();
        }
    }
}

static void
set_content_type_property(PyObject *dict, const CComPtr<IPortableDeviceValues> &properties) {
    GUID guid = GUID_NULL;
    BOOL is_folder = 0;

    if (SUCCEEDED(properties->GetGuidValue(WPD_OBJECT_CONTENT_TYPE, &guid)) && IsEqualGUID(guid, WPD_CONTENT_TYPE_FOLDER)) is_folder = 1;
    if (PyDict_SetItemString(dict, "is_folder", (is_folder) ? Py_True : Py_False) != 0) PyErr_Clear();
}

static void
set_properties(PyObject *obj, const CComPtr<IPortableDeviceValues> &values) {
    set_content_type_property(obj, values);

    set_string_property(obj, WPD_OBJECT_PARENT_ID, "parent_id", values);
    set_string_property(obj, WPD_OBJECT_NAME, "nominal_name", values);
    // set_string_property(obj, WPD_OBJECT_SYNC_ID, "sync_id", values);
    set_string_property(obj, WPD_OBJECT_ORIGINAL_FILE_NAME, "name", values);
    set_string_property(obj, WPD_OBJECT_PERSISTENT_UNIQUE_ID, "persistent_id", values);

    set_bool_property(obj, WPD_OBJECT_ISHIDDEN, "is_hidden", values);
    set_bool_property(obj, WPD_OBJECT_CAN_DELETE, "can_delete", values);
    set_bool_property(obj, WPD_OBJECT_ISSYSTEM, "is_system", values);

    set_size_property(obj, WPD_OBJECT_SIZE, "size", values);
    set_date_property(obj, WPD_OBJECT_DATE_MODIFIED, "modified", values);
    set_date_property(obj, WPD_OBJECT_DATE_CREATED, "created", values);
}

// }}}

// Single get filesystem {{{

static PyObject *
get_object_filename(IPortableDeviceProperties *devprops, IPortableDeviceKeyCollection *properties, const wchar_t *object_id) {
    CComPtr<IPortableDeviceValues> values;
    HRESULT hr;

    Py_BEGIN_ALLOW_THREADS;
    hr = devprops->GetValues(object_id, properties, &values);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get filename for object", hr);
        return NULL;
    }
    com_wchar_raii property;
    hr = values->GetStringValue(WPD_OBJECT_ORIGINAL_FILE_NAME, property.unsafe_address());
    if (SUCCEEDED(hr)) return PyUnicode_FromWideChar(property.ptr(), -1);
    hresult_set_exc("Failed to get original file name for object", hr);
    return NULL;
}


static PyObject *
get_object_properties(IPortableDeviceProperties *devprops, IPortableDeviceKeyCollection *properties, const wchar_t *object_id, HRESULT *get_properties_failed) {
    CComPtr<IPortableDeviceValues> values;
    HRESULT hr;
    *get_properties_failed = S_OK;

    Py_BEGIN_ALLOW_THREADS;
    hr = devprops->GetValues(object_id, properties, &values);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        *get_properties_failed = hr;
        return NULL;
    }

    pyobject_raii id(PyUnicode_FromWideChar(object_id, -1));
    if (!id) return NULL;
    PyObject *ans = Py_BuildValue("{s:O}", "id", id.ptr());
    if (ans == NULL) return NULL;
    set_properties(ans, values);
    return ans;
}

static bool
single_get_filesystem(
    unsigned int level,
    CComPtr<IPortableDeviceContent> &content,
    CComPtr<IPortableDevicePropVariantCollection> &object_ids,
    PyObject *callback,
    PyObject *ans,
    PyObject *subfolders) {
    DWORD num;
    HRESULT hr;
    CComPtr<IPortableDeviceProperties> devprops;

    hr = content->Properties(&devprops);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return false;
    }

    CComPtr<IPortableDeviceKeyCollection> properties(create_filesystem_properties_collection());
    if (!properties) return false;

    hr = object_ids->GetCount(&num);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get object id count", hr);
        return false;
    }

    for (DWORD i = 0; i < num; i++) {
        prop_variant pv;
        hr = object_ids->GetAt(i, &pv);
        pyobject_raii recurse;
        if (SUCCEEDED(hr) && pv.pwszVal != NULL) {
            HRESULT get_properties_failed;
            pyobject_raii item(get_object_properties(devprops, properties, pv.pwszVal, &get_properties_failed));
            if (!item) {
                if (get_properties_failed == S_OK) return false;
                fprintf(stderr, "Ignoring object with id: %ls because getting its properties failed with error:\n", pv.pwszVal);
                fflush(stderr);
                continue;
            }
            if (PyDict_SetItem(ans, PyDict_GetItemString(item.ptr(), "id"), item.ptr()) != 0) return false;
            if (callback) {
                pyobject_raii r(PyObject_CallFunction(callback, "OI", item.ptr(), level));
                if (r && PyObject_IsTrue(r.ptr())) recurse.attach(item.detach());
            }
        } else {
            hresult_set_exc("Failed to get item from IPortableDevicePropVariantCollection", hr);
            return false;
        }

        if (recurse) {
            if (PyList_Append(subfolders, PyDict_GetItemString(recurse.ptr(), "id")) == -1) return false;
        }
    }
    return true;
}
// }}}

// Bulk get filesystem {{{

class GetBulkPropertiesCallback : public IPortableDevicePropertiesBulkCallback {
  private:
    PyObject *items;
    PyObject *subfolders;
    unsigned int level;
    HANDLE complete;
    ULONG self_ref;
    PyObject *callback;
    HRESULT end_status;

    void
    do_one_object(CComPtr<IPortableDeviceValues> &properties) {
        com_wchar_raii property;
        if (!SUCCEEDED(properties->GetStringValue(WPD_OBJECT_ID, property.unsafe_address()))) return;
        pyobject_raii object_id(PyUnicode_FromWideChar(property.ptr(), -1));
        if (!object_id) {
            PyErr_Clear();
            return;
        }
        pyobject_raii obj(PyDict_GetItem(this->items, object_id.ptr()));
        if (!obj) {
            obj.attach(Py_BuildValue("{s:O}", "id", object_id.ptr()));
            if (!obj) {
                PyErr_Clear();
                return;
            }
            if (PyDict_SetItem(this->items, object_id.ptr(), obj.ptr()) != 0) {
                PyErr_Clear();
                return;
            }
        } else Py_INCREF(obj.ptr());
        set_properties(obj.ptr(), properties);
        if (callback) {
            pyobject_raii r(PyObject_CallFunction(callback, "OI", obj.ptr(), this->level));
            if (!r) PyErr_Clear();
            else if (r && PyObject_IsTrue(r.ptr())) {
                PyObject *borrowed = PyDict_GetItemString(obj.ptr(), "id");
                if (borrowed)
                    if (PyList_Append(this->subfolders, borrowed) != 0) PyErr_Clear();
            }
        }
    }

    void
    handle_values(IPortableDeviceValuesCollection *values) {
        DWORD num = 0;
        if (!items) return;
        if (!SUCCEEDED(values->GetCount(&num))) return;
        for (DWORD i = 0; i < num; i++) {
            CComPtr<IPortableDeviceValues> properties;
            if (SUCCEEDED(values->GetAt(i, &properties))) do_one_object(properties);
        }
    }


  public:
    GetBulkPropertiesCallback() : items(NULL), subfolders(NULL), level(0), complete(INVALID_HANDLE_VALUE), self_ref(0), callback(NULL) {}
    virtual ~GetBulkPropertiesCallback() {
        if (complete != INVALID_HANDLE_VALUE) CloseHandle(complete);
        complete = INVALID_HANDLE_VALUE;
    }

    bool
    start_processing(PyObject *items, PyObject *subfolders, unsigned int level, PyObject *callback) {
        complete = CreateEvent(NULL, FALSE, FALSE, NULL);
        if (complete == NULL || complete == INVALID_HANDLE_VALUE) return false;

        this->items = items;
        this->subfolders = subfolders;
        this->level = level;
        this->callback = callback;
        this->end_status = S_OK;
        self_ref = 0;
        return true;
    }
    HRESULT
    end_processing() {
        if (complete != INVALID_HANDLE_VALUE) CloseHandle(complete);
        items = NULL;
        subfolders = NULL;
        level = 0;
        complete = INVALID_HANDLE_VALUE;
        callback = NULL;
        return this->end_status;
    }

    bool
    handle_is_valid() const {
        return complete != INVALID_HANDLE_VALUE;
    }

    HRESULT __stdcall
    OnStart(REFGUID Context) {
        return S_OK;
    }

    HRESULT __stdcall
    OnEnd(REFGUID Context, HRESULT hrStatus) {
        if (complete != INVALID_HANDLE_VALUE) SetEvent(complete);
        this->end_status = hrStatus;
        return S_OK;
    }

    ULONG __stdcall
    AddRef() {
        InterlockedIncrement((long *)&self_ref);
        return self_ref;
    }
    ULONG __stdcall
    Release() {
        ULONG refcnt = self_ref - 1;
        if (InterlockedDecrement((long *)&self_ref) == 0) {
            delete this;
            return 0;
        }
        return refcnt;
    }
    HRESULT __stdcall
    QueryInterface(REFIID riid, LPVOID *obj) {
        HRESULT hr = S_OK;
        if (obj == NULL) {
            hr = E_INVALIDARG;
            return hr;
        }

        if ((riid == IID_IUnknown) || (riid == IID_IPortableDevicePropertiesBulkCallback)) {
            AddRef();
            *obj = this;
        } else {
            *obj = NULL;
            hr = E_NOINTERFACE;
        }
        return hr;
    }
    HRESULT __stdcall
    OnProgress(REFGUID Context, IPortableDeviceValuesCollection *values) {
        handle_values(values);
        return S_OK;
    }

    DWORD
    wait_for_messages(int seconds = 60) {
        DWORD wait_result;
        if (complete == INVALID_HANDLE_VALUE) return WAIT_OBJECT_0;
        Py_BEGIN_ALLOW_THREADS;
        wait_result = MsgWaitForMultipleObjects(1, &complete, FALSE, seconds * 1000, QS_ALLEVENTS);
        Py_END_ALLOW_THREADS;
        return wait_result;
    }
};


static bool
bulk_get_filesystem(
    unsigned int level,
    IPortableDevice *device,
    IPortableDevicePropertiesBulk *bulk_properties,
    CComPtr<IPortableDevicePropVariantCollection> &object_ids,
    PyObject *pycallback,
    PyObject *ans,
    PyObject *subfolders,
    bool *retry_with_single_get) {
    *retry_with_single_get = false;
    CComPtr<IPortableDeviceKeyCollection> properties(create_filesystem_properties_collection());
    if (!properties) return false;

    GetBulkPropertiesCallback *bulk_properties_callback = new (std::nothrow) GetBulkPropertiesCallback();
    if (!bulk_properties_callback) {
        PyErr_NoMemory();
        return false;
    }

    GUID guid_context;
    HRESULT hr;
    if (!bulk_properties_callback->start_processing(ans, subfolders, level, pycallback)) {
        delete bulk_properties_callback;
        PyErr_NoMemory();
        return false;
    }
    hr = bulk_properties->QueueGetValuesByObjectList(object_ids, properties, bulk_properties_callback, &guid_context);
    if (FAILED(hr)) {
        bulk_properties_callback->end_processing();
        delete bulk_properties_callback;
        hresult_set_exc("Failed to queue bulk property retrieval", hr);
        return false;
    }

    hr = bulk_properties->Start(guid_context);
    if (FAILED(hr)) {
        bulk_properties_callback->end_processing();
        delete bulk_properties_callback;
        hresult_set_exc("Failed to start bulk operation", hr);
        return false;
    }

    bulk_properties_callback->AddRef();
    while (!PyErr_Occurred()) {
        DWORD wait_result = bulk_properties_callback->wait_for_messages();
        if (wait_result == WAIT_OBJECT_0) {
            break;                                     // Event was signalled, bulk operation complete
        } else if (wait_result == WAIT_OBJECT_0 + 1) { // Messages need to be dispatched
            int pump_result = pump_waiting_messages();
            if (pump_result == 1) PyErr_SetString(PyExc_RuntimeError, "Application has been asked to quit.");
        } else if (wait_result == WAIT_TIMEOUT) {
            // 60 seconds with no updates, looks bad
            PyErr_SetString(WPDError, "The device seems to have hung.");
        } else if (wait_result == WAIT_ABANDONED_0) {
            // This should never happen
            PyErr_SetString(WPDError, "An unknown error occurred (mutex abandoned)");
        } else {
            // The wait failed for some reason
            const char buf[256] = {0};
            _snprintf_s((char *const)buf, sizeof(buf) - 1, _TRUNCATE, "handle wait failed in bulk filesystem get at file: %s line: %d", __FILE__, __LINE__);
            PyErr_SetExcFromWindowsErrWithFilename(WPDError, 0, buf);
        }
    }
    hr = bulk_properties_callback->end_processing();
    if (PyErr_Occurred()) {
        bulk_properties->Cancel(guid_context);
        pump_waiting_messages();
    }
    bulk_properties_callback->Release();
    if (PyErr_Occurred()) return false;
    if (FAILED(hr)) {
        fprintf(stderr, "Bulk get of MTP filesystem properties failed for this folder, retrying with single gets.\n");
        *retry_with_single_get = true;
        return false;
    }
    return true;
}

// }}}

// find_objects_in() {{{
static bool
find_objects_in(
    CComPtr<IPortableDeviceContent> &content, CComPtr<IPortableDevicePropVariantCollection> &object_ids, const wchar_t *parent_id, bool *enum_failed) {
    /*
     * Find all children of the object identified by parent_id.
     * The child ids are put into object_ids. Returns False if any errors
     * occurred (also sets the python exception).
     */
    CComPtr<IEnumPortableDeviceObjectIDs> children;
    HRESULT hr = S_OK, hr2 = S_OK;
    *enum_failed = false;

    Py_BEGIN_ALLOW_THREADS;
    hr = content->EnumObjects(0, parent_id, NULL, &children);
    Py_END_ALLOW_THREADS;

    if (FAILED(hr)) {
        fwprintf(stderr, L"Failed to EnumObjects() for object id: %s with hr: %x retrying with a sleep.\n", parent_id, hr);
        fflush(stderr);
        Py_BEGIN_ALLOW_THREADS;
        Sleep(500);
        hr = content->EnumObjects(0, parent_id, NULL, &children);
        Py_END_ALLOW_THREADS;
        if (FAILED(hr)) {
            pyobject_raii parent_name(PyUnicode_FromWideChar(parent_id, -1));
            hresult_set_exc("Failed to EnumObjects() of folder from device", hr, parent_name.ptr());
            *enum_failed = true;
            return false;
        }
    }

    wchar_t *child_ids[64];
    prop_variant pv(VT_LPWSTR);
    DWORD fetched;
    while (true) {
        Py_BEGIN_ALLOW_THREADS;
        hr = children->Next(64u, child_ids, &fetched);
        Py_END_ALLOW_THREADS;
        if (SUCCEEDED(hr) && fetched) {
            for (DWORD i = 0; i < fetched; i++) {
                pv.pwszVal = child_ids[i];
                hr2 = object_ids->Add(&pv);
                pv.pwszVal = NULL;
                CoTaskMemFree(child_ids[i]);
                child_ids[i] = NULL;
                if (FAILED(hr2)) {
                    for (DWORD c = i + 1; c < fetched; c++) CoTaskMemFree(child_ids[c]);
                    hresult_set_exc("Failed to add child id to propvariantcollection", hr2);
                    return false;
                }
            }
        } else {
            if (hr == S_FALSE && !fetched) break;
            pyobject_raii parent_name(PyUnicode_FromWideChar(parent_id, -1));
            hresult_set_exc("Failed to EnumObjects()->Next() of folder from device", hr, parent_name.ptr());
            return false;
        }
    }
    return true;
} // }}}

static IPortableDeviceValues *
create_object_properties(const wchar_t *parent_id, const wchar_t *name, const GUID content_type, unsigned PY_LONG_LONG size) { // {{{
    CComPtr<IPortableDeviceValues> values;
    HRESULT hr;
    prop_variant timestamp(VT_DATE);
    SYSTEMTIME systemtime;
    GetLocalTime(&systemtime);
    if (!SystemTimeToVariantTime(&systemtime, &timestamp.date)) {
        LONG err = GetLastError();
        hr = HRESULT_FROM_WIN32(err);
        hresult_set_exc("Failed to convert system time to variant time", hr);
        return NULL;
    }

    hr = values.CoCreateInstance(CLSID_PortableDeviceValues, NULL, CLSCTX_INPROC_SERVER);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create values interface", hr);
        return NULL;
    }

#define A(func, name, key)                                    \
    hr = values->func(name, key);                             \
    if (FAILED(hr)) {                                         \
        hresult_set_exc("Failed to set " #name " value", hr); \
        return NULL;                                          \
    }
    A(SetStringValue, WPD_OBJECT_PARENT_ID, parent_id);
    A(SetStringValue, WPD_OBJECT_NAME, name);
    A(SetStringValue, WPD_OBJECT_ORIGINAL_FILE_NAME, name);
    A(SetGuidValue, WPD_OBJECT_FORMAT, WPD_OBJECT_FORMAT_UNSPECIFIED);
    A(SetGuidValue, WPD_OBJECT_CONTENT_TYPE, content_type);
    A(SetValue, WPD_OBJECT_DATE_CREATED, &timestamp);
    A(SetValue, WPD_OBJECT_DATE_MODIFIED, &timestamp);
    if (!IsEqualGUID(WPD_CONTENT_TYPE_FOLDER, content_type)) { A(SetUnsignedLargeIntegerValue, WPD_OBJECT_SIZE, size); }
#undef A
    return values.Detach();
} // }}}

PyObject *
list_folder(IPortableDevice *device, CComPtr<IPortableDeviceContent> &content, IPortableDevicePropertiesBulk *bulk_properties, const wchar_t *folder_id) {
    HRESULT hr;
    CComPtr<IPortableDevicePropVariantCollection> object_ids;
    Py_BEGIN_ALLOW_THREADS;
    hr = object_ids.CoCreateInstance(CLSID_PortableDevicePropVariantCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create propvariantcollection", hr);
        return NULL;
    }
    pyobject_raii ans(PyDict_New());
    if (!ans) return NULL;

    bool enum_failed = false;
    if (!find_objects_in(content, object_ids, folder_id, &enum_failed)) return NULL;

#define single_get \
    if (!single_get_filesystem(0, content, object_ids, NULL, ans.ptr(), NULL)) return NULL;
    if (bulk_properties) {
        bool retry_with_single_get;
        if (!bulk_get_filesystem(0, device, bulk_properties, object_ids, NULL, ans.ptr(), NULL, &retry_with_single_get)) {
            if (retry_with_single_get) {
                single_get;
            } else return NULL;
        }
    } else {
        single_get;
    }
#undef single_get
    return ans.detach();
}

PyObject *
get_metadata(CComPtr<IPortableDeviceContent> &content, const wchar_t *object_id) {
    CComPtr<IPortableDeviceKeyCollection> properties(create_filesystem_properties_collection());
    if (!properties) return NULL;
    CComPtr<IPortableDeviceProperties> devprops;
    HRESULT hr = content->Properties(&devprops);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return NULL;
    }
    HRESULT get_properties_failed;
    PyObject *ans = get_object_properties(devprops, properties, object_id, &get_properties_failed);
    if (ans) return ans;
    if (get_properties_failed != S_OK) {
        pyobject_raii name(PyUnicode_FromWideChar(object_id, -1));
        hresult_set_exc("Getting properties in get_metadata() failed", get_properties_failed, name.ptr());
    }
    return NULL;
}

PyObject *
find_in_parent(CComPtr<IPortableDeviceContent> &content, const wchar_t *parent_id, PyObject *name) {
    HRESULT hr;
    CComPtr<IPortableDevicePropVariantCollection> object_ids;
    Py_BEGIN_ALLOW_THREADS;
    hr = object_ids.CoCreateInstance(CLSID_PortableDevicePropVariantCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create propvariantcollection", hr);
        return NULL;
    }

    bool enum_failed = false;
    if (!find_objects_in(content, object_ids, parent_id, &enum_failed)) return NULL;
    DWORD num;
    CComPtr<IPortableDeviceProperties> devprops;

    hr = content->Properties(&devprops);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return NULL;
    }

    CComPtr<IPortableDeviceKeyCollection> properties(create_filesystem_properties_collection(true));
    if (!properties) return NULL;

    hr = object_ids->GetCount(&num);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get object id count", hr);
        return NULL;
    }

    for (DWORD i = 0; i < num; i++) {
        prop_variant pv;
        hr = object_ids->GetAt(i, &pv);
        if (SUCCEEDED(hr) && pv.pwszVal != NULL) {
            pyobject_raii item(get_object_filename(devprops, properties, pv.pwszVal));
            if (!item) {
                if (PyErr_Occurred()) { PyErr_Clear(); };
                continue;
            }
            pyobject_raii q(PyObject_CallMethod(item.ptr(), "lower", NULL));
            if (!q) return NULL;
            if (PyUnicode_Compare(q.ptr(), name) == 0) return PyUnicode_FromWideChar(pv.pwszVal, -1);
        }
    }
    return NULL;
}


static bool
get_files_and_folders(
    unsigned int level,
    IPortableDevice *device,
    CComPtr<IPortableDeviceContent> &content,
    IPortableDevicePropertiesBulk *bulk_properties,
    const wchar_t *parent_id,
    PyObject *callback,
    PyObject *ans) { // {{{
    CComPtr<IPortableDevicePropVariantCollection> object_ids;
    HRESULT hr;

    pyobject_raii subfolders(PyList_New(0));
    if (!subfolders) return false;

    Py_BEGIN_ALLOW_THREADS;
    hr = object_ids.CoCreateInstance(CLSID_PortableDevicePropVariantCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create propvariantcollection", hr);
        return false;
    }

    bool enum_failed = false;
    if (!find_objects_in(content, object_ids, parent_id, &enum_failed)) {
        // There are quite a few devices where EnumObjects fails for some folders, so unless it is the root folder ignore the failure.
        if (!enum_failed || !level) return false;
        PyErr_Print();
        fwprintf(stderr, L"Ignoring failure of EnumObjects() at level %u\n", level);
        fflush(stderr);
        return true;
    }

#define single_get \
    if (!single_get_filesystem(level, content, object_ids, callback, ans, subfolders.ptr())) return false;
    if (bulk_properties != NULL) {
        bool retry_with_single_get;
        if (!bulk_get_filesystem(level, device, bulk_properties, object_ids, callback, ans, subfolders.ptr(), &retry_with_single_get)) {
            if (retry_with_single_get) {
                single_get;
            } else return false;
        }
    } else {
        single_get;
    }
#undef single_get

    for (Py_ssize_t i = 0; i < PyList_GET_SIZE(subfolders.ptr()); i++) {
        wchar_raii child_id(PyUnicode_AsWideCharString(PyList_GET_ITEM(subfolders.ptr(), i), NULL));
        if (!child_id) return false;
        if (!get_files_and_folders(level + 1, device, content, bulk_properties, child_id.ptr(), callback, ans)) return false;
    }
    return true;
} // }}}

PyObject *
get_filesystem(IPortableDevice *device, const wchar_t *storage_id, IPortableDevicePropertiesBulk *bulk_properties, PyObject *callback) { // {{{
    CComPtr<IPortableDeviceContent> content;
    HRESULT hr;

    pyobject_raii ans(PyDict_New());
    if (!ans) return NULL;

    Py_BEGIN_ALLOW_THREADS;
    hr = device->Content(&content);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create content interface", hr);
        return NULL;
    }

    if (!get_files_and_folders(0, device, content, bulk_properties, storage_id, callback, ans.ptr())) return NULL;
    return ans.detach();
} // }}}

PyObject *
get_file(IPortableDevice *device, const wchar_t *object_id, PyObject *dest, PyObject *callback) { // {{{
    CComPtr<IPortableDeviceContent> content;
    CComPtr<IPortableDeviceResources> resources;
    CComPtr<IPortableDeviceProperties> devprops;
    CComPtr<IPortableDeviceValues> values;
    CComPtr<IPortableDeviceKeyCollection> properties;
    CComPtr<IStream> stream;

    HRESULT hr;
    DWORD bufsize = 4096;
    ULONG bytes_read = 0, total_read = 0;
    ULONGLONG filesize = 0;

    Py_BEGIN_ALLOW_THREADS;
    hr = device->Content(&content);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create content interface", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = content->Properties(&devprops);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = properties.CoCreateInstance(CLSID_PortableDeviceKeyCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create filesystem properties collection", hr);
        return NULL;
    }
    hr = properties->Add(WPD_OBJECT_SIZE);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to add filesize property to properties collection", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = devprops->GetValues(object_id, properties, &values);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get filesize for object", hr);
        return NULL;
    }
    hr = values->GetUnsignedLargeIntegerValue(WPD_OBJECT_SIZE, &filesize);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get filesize from values collection", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = content->Transfer(&resources);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create resources interface", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = resources->GetStream(object_id, WPD_RESOURCE_DEFAULT, STGM_READ, &bufsize, &stream);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        if (HRESULT_FROM_WIN32(ERROR_BUSY) == hr) {
            PyErr_SetString(WPDFileBusy, "Object is in use");
        } else hresult_set_exc("Failed to create stream interface to read from object", hr);
        return NULL;
    }

    generic_raii<char *, pymem_free> buf(reinterpret_cast<char *>(PyMem_Malloc(bufsize)));
    if (!buf) return PyErr_NoMemory();

    while (total_read < filesize) {
        bytes_read = 0;
        Py_BEGIN_ALLOW_THREADS;
        hr = stream->Read(buf.ptr(), bufsize, &bytes_read);
        Py_END_ALLOW_THREADS;
        if (hr == STG_E_ACCESSDENIED) {
            PyErr_SetFromWindowsErr(ERROR_ACCESS_DENIED);
            return NULL;
        } else if (SUCCEEDED(hr)) {
            if (bytes_read > 0) {
                total_read += bytes_read;
                Py_ssize_t br = bytes_read;
                pyobject_raii res(PyObject_CallMethod(dest, "write", "y#", buf.ptr(), br));
                if (!res) { return NULL; }
                if (callback != NULL) { pyobject_raii r(PyObject_CallFunction(callback, "kK", total_read, filesize)); }
            }
        } else {
            hresult_set_exc("Failed to read file from device", hr);
            return NULL;
        }

        if (bytes_read == 0) {
            pyobject_raii r(PyObject_CallMethod(dest, "flush", NULL));
            break;
        }
    }

    if (total_read < filesize) {
        PyErr_SetString(WPDError, "Failed to read all data from file");
        return NULL;
    }
    Py_RETURN_NONE;
} // }}}

PyObject *
create_folder(IPortableDevice *device, const wchar_t *parent_id, const wchar_t *name) { // {{{
    CComPtr<IPortableDeviceContent> content;
    CComPtr<IPortableDeviceValues> values;
    CComPtr<IPortableDeviceProperties> devprops;
    CComPtr<IPortableDeviceKeyCollection> properties;
    HRESULT hr;

    values = create_object_properties(parent_id, name, WPD_CONTENT_TYPE_FOLDER, 0);
    if (!values) return NULL;

    Py_BEGIN_ALLOW_THREADS;
    hr = device->Content(&content);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create content interface", hr);
        return NULL;
    }

    hr = content->Properties(&devprops);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return NULL;
    }

    properties = create_filesystem_properties_collection();
    if (!properties) return NULL;

    wchar_raii newid;
    Py_BEGIN_ALLOW_THREADS;
    hr = content->CreateObjectWithPropertiesOnly(values, newid.unsafe_address());
    Py_END_ALLOW_THREADS;
    if (FAILED(hr) || !newid) {
        hresult_set_exc("Failed to create folder", hr);
        return NULL;
    }

    HRESULT get_properties_failed;
    PyObject *ans = get_object_properties(devprops, properties, newid.ptr(), &get_properties_failed);
    if (ans) return ans;
    if (get_properties_failed != S_OK) {
        pyobject_raii n(PyUnicode_FromWideChar(name, -1));
        hresult_set_exc("Getting properties failed for created folder", get_properties_failed, n.ptr());
    }
    return NULL;
} // }}}

PyObject *
delete_object(IPortableDevice *device, const wchar_t *object_id) { // {{{
    CComPtr<IPortableDeviceContent> content;
    CComPtr<IPortableDevicePropVariantCollection> object_ids;
    HRESULT hr;

    Py_BEGIN_ALLOW_THREADS;
    hr = object_ids.CoCreateInstance(CLSID_PortableDevicePropVariantCollection, NULL, CLSCTX_INPROC_SERVER);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create propvariantcollection", hr);
        return NULL;
    }

    prop_variant pv(VT_LPWSTR);
    pv.pwszVal = (wchar_t *)object_id;
    hr = object_ids->Add(&pv);
    pv.pwszVal = NULL;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to add device id to propvariantcollection", hr);
        return NULL;
    }

    Py_BEGIN_ALLOW_THREADS;
    hr = device->Content(&content);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create content interface", hr);
        return NULL;
    }

    hr = content->Delete(PORTABLE_DEVICE_DELETE_NO_RECURSION, object_ids, NULL);
    if (hr == HRESULT_FROM_WIN32(ERROR_NOT_FOUND) || SUCCEEDED(hr)) { Py_RETURN_NONE; }

    if (hr == E_ACCESSDENIED) {
        PyErr_SetExcFromWindowsErr(WPDError, ERROR_ACCESS_DENIED);
    } else if (hr == HRESULT_FROM_WIN32(ERROR_DIR_NOT_EMPTY) || hr == HRESULT_FROM_WIN32(ERROR_INVALID_OPERATION)) {
        PyErr_SetString(WPDError, "Cannot delete object as it has children");
    } else hresult_set_exc("Cannot delete object", hr);
    return NULL;

} // }}}

PyObject *
put_file(IPortableDevice *device, const wchar_t *parent_id, const wchar_t *name, PyObject *src, unsigned PY_LONG_LONG size, PyObject *callback) { // {{{
    CComPtr<IPortableDeviceContent> content;
    CComPtr<IPortableDeviceValues> values;
    CComPtr<IPortableDeviceProperties> devprops;
    CComPtr<IPortableDeviceKeyCollection> properties;
    CComPtr<IStream> temp;
    CComPtr<IPortableDeviceDataStream> dest;
    HRESULT hr;
    DWORD bufsize = 0;
    Py_ssize_t bytes_read = 0;
    ULONG bytes_written = 0;
    unsigned long long total_written = 0;

    values = create_object_properties(parent_id, name, WPD_CONTENT_TYPE_GENERIC_FILE, size);
    if (!values) return NULL;

    Py_BEGIN_ALLOW_THREADS;
    hr = device->Content(&content);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create content interface", hr);
        return NULL;
    }

    hr = content->Properties(&devprops);
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get IPortableDeviceProperties interface", hr);
        return NULL;
    }

    properties = create_filesystem_properties_collection();
    if (!properties) return NULL;

    Py_BEGIN_ALLOW_THREADS;
    hr = content->CreateObjectWithPropertiesAndData(values, &temp, &bufsize, NULL);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        if (HRESULT_FROM_WIN32(ERROR_BUSY) == hr) {
            PyErr_SetString(WPDFileBusy, "Object is in use");
        } else hresult_set_exc("Failed to create stream interface to write to object", hr);
        return NULL;
    }

    hr = temp->QueryInterface(IID_PPV_ARGS(&dest));
    if (FAILED(hr)) {
        hresult_set_exc("Failed to create IPortableDeviceStream", hr);
        return NULL;
    }

    if (bufsize == 0) bufsize = 256 * 1024;
    // Read the source in large blocks and write each block to the device in
    // chunks of the device's optimal transfer size without holding the GIL.
    // This avoids pauses between consecutive writes caused by waiting for the
    // GIL, which can cause flaky device firmware to abort large transfers.
    const DWORD chunks_per_block = bufsize < PUT_FILE_BLOCK_SIZE ? PUT_FILE_BLOCK_SIZE / bufsize : 1;
    const Py_ssize_t block_size = (Py_ssize_t)bufsize * (Py_ssize_t)chunks_per_block;
    while (true) {
#define ABORT           \
    {                   \
        dest->Revert(); \
        return NULL;    \
    }
        pyobject_raii raw(PyObject_CallMethod(src, "read", "n", block_size));
        if (!raw) ABORT;
        char *buffer;
        if (PyBytes_AsStringAndSize(raw.ptr(), &buffer, &bytes_read) == -1) ABORT;
        if (bytes_read == 0) { break; }
        Py_ssize_t offset = 0;
        hr = S_OK;
        Py_BEGIN_ALLOW_THREADS;
        while (offset < bytes_read) {
            const Py_ssize_t remaining = bytes_read - offset;
            const ULONG chunk_size = remaining < (Py_ssize_t)bufsize ? (ULONG)remaining : (ULONG)bufsize;
            bytes_written = 0;
            hr = dest->Write(buffer + offset, chunk_size, &bytes_written);
            if (FAILED(hr) || bytes_written != chunk_size) break;
            offset += bytes_written;
        }
        Py_END_ALLOW_THREADS;
        if (hr == STG_E_MEDIUMFULL) {
            PyErr_SetString(WPDError, "Cannot write to device as it is full");
            ABORT;
        }
        if (hr == STG_E_ACCESSDENIED) {
            PyErr_SetExcFromWindowsErr(WPDError, ERROR_ACCESS_DENIED);
            ABORT;
        }
        if (hr == STG_E_WRITEFAULT) {
            PyErr_SetString(WPDError, "Cannot write to file as there was a disk I/O error");
            ABORT;
        }
        if (FAILED(hr)) {
            hresult_set_exc("Cannot write to file", hr);
            ABORT;
        }
        if (offset != bytes_read) {
            PyErr_SetString(WPDError, "Writing to file failed, not all bytes were written");
            ABORT;
        }
        total_written += (unsigned long long)bytes_read;
        if (callback != NULL) {
            pyobject_raii r(PyObject_CallFunction(callback, "KK", total_written, size));
            if (!r) ABORT;
        }
#undef ABORT
    }
    Py_BEGIN_ALLOW_THREADS;
    hr = dest->Commit(STGC_DEFAULT);
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to write data to file, commit failed", hr);
        return NULL;
    }
    if (callback != NULL) {
        pyobject_raii r(PyObject_CallFunction(callback, "KK", total_written, size));
        if (!r) return NULL;
    }

    com_wchar_raii newid;
    Py_BEGIN_ALLOW_THREADS;
    hr = dest->GetObjectID(newid.unsafe_address());
    Py_END_ALLOW_THREADS;
    if (FAILED(hr)) {
        hresult_set_exc("Failed to get id of newly created file", hr);
        return NULL;
    }

    HRESULT get_properties_failed;
    PyObject *ans = get_object_properties(devprops, properties, newid.ptr(), &get_properties_failed);
    if (ans) return ans;
    if (get_properties_failed != S_OK) {
        pyobject_raii n(PyUnicode_FromWideChar(name, -1));
        hresult_set_exc("Get properties failed for written file", get_properties_failed, n.ptr());
    }
    return NULL;
} // }}}

} // namespace wpd
