#include <mutex>
#include <string>
#include <tuple>
#include <type_traits>
#include <utility>
#include <vector>

#include <nanobind/nanobind.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/tuple.h>
#include <nanobind/stl/vector.h>

#include <RtMidi.h>

namespace nb = nanobind;
using namespace nb::literals;

// What Python set as a callback. RtMidi gets a pointer to this. It stays valid as
// long as the client does, while the callback may change at any time.
class Callback {
public:
    void set(nb::object function, nb::object data)
    {
        // Swap, so that the earlier objects are released after the lock is.
        nb::ft_lock_guard lock(mutex_);
        std::swap(function_, function);
        std::swap(data_, data);
    }

    std::pair<nb::object, nb::object> get()
    {
        nb::ft_lock_guard lock(mutex_);
        return { function_, data_ };
    }

    bool is_set()
    {
        nb::ft_lock_guard lock(mutex_);
        return function_.is_valid();
    }

private:
    nb::ft_mutex mutex_; // Without the GIL, RtMidi's thread may read meanwhile.
    nb::object function_;
    nb::object data_;
};

// A client that one thread at a time may use. Recursive, since an error callback
// may use the client that reports the error.
struct Lockable {
    std::recursive_mutex mutex;
};

// How many calls into RtMidi this thread is making for Python.
thread_local int calls_from_python = 0;

struct CallFromPython {
    CallFromPython() { ++calls_from_python; }
    ~CallFromPython() { --calls_from_python; }
};

// Call RtMidi for Python, then raise what an error callback raised meanwhile.
template <typename F>
auto call_rtmidi(F&& function)
{
    auto run = [&] {
        CallFromPython call;
        return function();
    };
    if constexpr (std::is_void_v<decltype(function())>) {
        run();
        if (PyErr_Occurred()) {
            nb::raise_python_error();
        }
    } else {
        auto result = run();
        if (PyErr_Occurred()) {
            nb::raise_python_error();
        }
        return result;
    }
}

// Bind a method of RtMidi that may wait, for example for its input thread. That
// thread needs the GIL to run a callback, so release it. The client is locked
// instead, as RtMidi doesn't expect calls from several threads at once.
template <typename Self, typename R, typename Class, typename... Args>
auto rtmidi_method(R (Class::*method)(Args...))
{
    return [method](Self& self, Args... args) {
        return call_rtmidi([&] {
            nb::gil_scoped_release release;
            std::lock_guard lock(dynamic_cast<Lockable&>(self).mutex);
            return (self.*method)(args...);
        });
    };
}

void callback_function(double timeStamp, std::vector<unsigned char>* message,
    void* userData)
{
    nb::gil_scoped_acquire gil;
    auto [function, data] = static_cast<Callback*>(userData)->get();
    if (!function.is_valid()) {
        return; // Cancelled while this thread waited for the GIL.
    }
    try {
        function(message, timeStamp, data);
    } catch (nb::python_error& e) {
        e.discard_as_unraisable(__func__);
    }
}

void error_callback_function(RtMidiError::Type type,
    const std::string& errorText, void* userData)
{
    // RtMidi doesn't expect exceptions here, and nothing catches them on a
    // thread of its own. So none may leave this function: call_rtmidi() raises
    // the first one, and the others are reported.
    nb::gil_scoped_acquire gil;
    auto [function, data] = static_cast<Callback*>(userData)->get();
    auto call_function = [&, &function = function, &data = data](bool raise) {
        try {
            function(type, errorText, data);
        } catch (nb::python_error& e) {
            if (raise) {
                e.restore();
            } else {
                e.discard_as_unraisable("error_callback_function");
            }
        }
    };
    if (PyErr_Occurred()) {
        nb::error_scope first_error;
        call_function(false);
    } else {
        call_function(calls_from_python > 0);
    }
}

template <typename RtMidiType>
class PyRtMidi : public RtMidiType, public Lockable {
public:
    using RtMidiType::RtMidiType;

    ~PyRtMidi() noexcept override
    {
        RtMidiType::setErrorCallback(nullptr, nullptr);
    }

    void set_error_callback(nb::callable callback, nb::object data)
    {
        error_callback_.set(std::move(callback), std::move(data));
        RtMidiType::setErrorCallback(&error_callback_function, &error_callback_);
    }

private:
    Callback error_callback_;
};

class PyRtMidiIn : public PyRtMidi<RtMidiIn> {
public:
    using PyRtMidi<RtMidiIn>::PyRtMidi;

    ~PyRtMidiIn() noexcept override
    {
        // RtMidi's input thread uses callback_, so it has to end first.
        nb::gil_scoped_release release;
        RtMidiIn::closePort();
    }

    void cancel_callback()
    {
        call_rtmidi([&] { RtMidiIn::cancelCallback(); });
        callback_.set({ }, { });
    }

    void set_callback(nb::callable callback, nb::object data)
    {
        const bool replacing = callback_.is_set();
        callback_.set(std::move(callback), std::move(data));
        if (!replacing) {
            call_rtmidi([&] { RtMidiIn::setCallback(&callback_function, &callback_); });
        }
    }

private:
    Callback callback_;
};

using PyRtMidiOut = PyRtMidi<RtMidiOut>;

// Module definition

NB_MODULE(rtmidi_ext, m)
{
    m.doc() = R"pbdoc(
        Low-level Python/RtMidi bindings.

        ..  note::

            Please use the higher-level classes defined in :py:mod:`supriya_midi.core` instead.
    )pbdoc";

    nb::enum_<RtMidi::Api>(m, "RtMidiAPI", nb::is_arithmetic())
        .value("UNSPECIFIED", RtMidi::UNSPECIFIED)
        .value("MACOSX_CORE", RtMidi::MACOSX_CORE)
        .value("LINUX_ALSA", RtMidi::LINUX_ALSA)
        .value("UNIX_JACK", RtMidi::UNIX_JACK)
        .value("WINDOWS_MM", RtMidi::WINDOWS_MM)
        .value("WEB_MIDI", RtMidi::WEB_MIDI_API)
        .value("RTMIDI_DUMMY", RtMidi::RTMIDI_DUMMY);

    nb::enum_<RtMidiError::Type>(m, "RtMidiErrorType")
        .value("WARNING", RtMidiError::WARNING)
        .value("DEBUG_WARNING", RtMidiError::DEBUG_WARNING)
        .value("UNSPECIFIED", RtMidiError::UNSPECIFIED)
        .value("NO_DEVICES_FOUND", RtMidiError::NO_DEVICES_FOUND)
        .value("INVALID_DEVICE", RtMidiError::INVALID_DEVICE)
        .value("MEMORY_ERROR", RtMidiError::MEMORY_ERROR)
        .value("INVALID_PARAMETER", RtMidiError::INVALID_PARAMETER)
        .value("INVALID_USE", RtMidiError::INVALID_USE)
        .value("DRIVER_ERROR", RtMidiError::DRIVER_ERROR)
        .value("SYSTEM_ERROR", RtMidiError::SYSTEM_ERROR)
        .value("THREAD_ERROR", RtMidiError::THREAD_ERROR);

    nb::class_<RtMidi>(m, "RtMidi")
        .def_static("check_api_availability", [](RtMidi::Api api) {
                RtMidi::RtMidiApiAvailability availability = RtMidi::checkApiAvailability(api);
                return std::make_tuple(
                    availability.available,
                    availability.message,
                    availability.installUrl
                ); }, nb::arg("api"))
        .def_static("get_api_display_name", &RtMidi::getApiDisplayName, nb::arg("api"))
        .def_static("get_api_name", &RtMidi::getApiName, nb::arg("api"))
        .def_static("get_compiled_api", []() {
                std::vector<RtMidi::Api> apis;
                RtMidi::getCompiledApi(apis);
                return apis; })
        .def_static("get_compiled_api_by_name", &RtMidi::getCompiledApiByName, nb::arg("name"))
        .def_static("get_version", &RtMidi::getVersion)
        .def("close_port", rtmidi_method<RtMidi>(&RtMidi::closePort))
        .def("get_port_count", rtmidi_method<RtMidi>(&RtMidi::getPortCount))
        .def("get_port_name", rtmidi_method<RtMidi>(&RtMidi::getPortName), nb::arg("port_number") = 0)
        .def("open_port", rtmidi_method<RtMidi>(&RtMidi::openPort), nb::arg("port_number") = 0, nb::arg("port_name") = "RtMidi")
        .def("open_virtual_port", rtmidi_method<RtMidi>(&RtMidi::openVirtualPort), nb::arg("port_name") = "RtMidi")
        .def("set_client_name", rtmidi_method<RtMidi>(&RtMidi::setClientName), nb::arg("client_name"))
        .def("set_error_callback", [](RtMidi& self, nb::callable callback, nb::object data) {
                if (auto* midi_in = dynamic_cast<PyRtMidiIn*>(&self)) {
                    midi_in->set_error_callback(callback, data);
                } else if (auto* midi_out = dynamic_cast<PyRtMidiOut*>(&self)) {
                    midi_out->set_error_callback(callback, data);
                } }, nb::lock_self(), nb::arg("callback"), nb::arg("data") = nb::none())
        .def("set_port_name", rtmidi_method<RtMidi>(&RtMidi::setPortName), nb::arg("port_name"));

    nb::class_<PyRtMidiIn, RtMidi>(m, "RtMidiIn")
        .def(nb::init<RtMidi::Api, const std::string&, unsigned int>(),
            nb::arg("api") = RtMidi::Api::UNSPECIFIED,
            nb::arg("client_name") = "RtMidi Input Client",
            nb::arg("queue_size_limit") = 1024)
        .def("cancel_callback", &PyRtMidiIn::cancel_callback, nb::lock_self())
        .def("get_current_api", &PyRtMidiIn::getCurrentApi)
        .def("get_message", [](PyRtMidiIn& self) {
                std::vector<unsigned char> message;
                double timeStamp = call_rtmidi([&] { return self.getMessage(&message); });
                return std::make_tuple(message, timeStamp); }, nb::lock_self())
        .def("ignore_types", &PyRtMidiIn::ignoreTypes, nb::lock_self(), nb::arg("sysex") = true, nb::arg("timing") = true, nb::arg("active_sense") = true)
        .def("set_buffer_size", rtmidi_method<PyRtMidiIn>(&PyRtMidiIn::setBufferSize), nb::arg("size") = 1024, nb::arg("count") = 4)
        .def("set_callback", &PyRtMidiIn::set_callback, nb::lock_self(), nb::arg("callback"), nb::arg("data") = nb::none());

    nb::class_<PyRtMidiOut, RtMidi>(m, "RtMidiOut")
        .def(nb::init<RtMidi::Api, const std::string&>(),
            nb::arg("api") = RtMidi::Api::UNSPECIFIED,
            nb::arg("client_name") = "RtMidi Output Client")
        .def("get_current_api", &PyRtMidiOut::getCurrentApi)
        .def("send_message",
            rtmidi_method<PyRtMidiOut>(
                nb::overload_cast<const std::vector<unsigned char>*>(
                    &PyRtMidiOut::sendMessage)),
            nb::arg("message"));
}
