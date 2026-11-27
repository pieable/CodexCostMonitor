#pragma once
#include <map>
#include <string>
#include <vector>
#include <cwchar>

namespace mini_json {
struct Value {
    enum class Kind { null_value, boolean, number, string, array, object } kind = Kind::null_value;
    bool boolean_value = false;
    double number_value = 0;
    std::wstring string_value;
    std::vector<Value> array_value;
    std::map<std::wstring, Value> object_value;

    const Value& get(const std::wstring& key) const {
        static const Value empty;
        auto it = object_value.find(key);
        return it == object_value.end() ? empty : it->second;
    }
    std::wstring string_or(const std::wstring& fallback = L"") const {
        return kind == Kind::string ? string_value : fallback;
    }
    double number_or(double fallback = 0) const {
        if (kind == Kind::number) return number_value;
        if (kind == Kind::boolean) return boolean_value ? 1 : 0;
        return fallback;
    }
    bool bool_or(bool fallback = false) const {
        if (kind == Kind::boolean) return boolean_value;
        if (kind == Kind::number) return number_value != 0;
        return fallback;
    }
    bool is_null() const { return kind == Kind::null_value; }
};

class Parser {
    const std::wstring& input;
    size_t pos = 0;
    void space() { while (pos < input.size() && iswspace(input[pos])) ++pos; }
    wchar_t take() { return pos < input.size() ? input[pos++] : 0; }
    bool consume(wchar_t c) { space(); if (pos < input.size() && input[pos] == c) { ++pos; return true; } return false; }
    static unsigned hex(wchar_t c) {
        if (c >= L'0' && c <= L'9') return c - L'0';
        if (c >= L'a' && c <= L'f') return c - L'a' + 10;
        if (c >= L'A' && c <= L'F') return c - L'A' + 10;
        return 0;
    }
    std::wstring parse_string() {
        std::wstring out;
        if (take() != L'"') return out;
        while (pos < input.size()) {
            wchar_t c = take();
            if (c == L'"') break;
            if (c != L'\\') { out.push_back(c); continue; }
            c = take();
            switch (c) {
            case L'"': case L'\\': case L'/': out.push_back(c); break;
            case L'b': out.push_back(L'\b'); break;
            case L'f': out.push_back(L'\f'); break;
            case L'n': out.push_back(L'\n'); break;
            case L'r': out.push_back(L'\r'); break;
            case L't': out.push_back(L'\t'); break;
            case L'u': {
                unsigned cp = 0;
                for (int i = 0; i < 4 && pos < input.size(); ++i) cp = cp * 16 + hex(take());
                out.push_back((wchar_t)cp);
                break;
            }
            default: out.push_back(c); break;
            }
        }
        return out;
    }
    Value parse_value() {
        space(); Value v;
        if (pos >= input.size()) return v;
        if (input[pos] == L'"') { v.kind = Value::Kind::string; v.string_value = parse_string(); return v; }
        if (consume(L'{')) {
            v.kind = Value::Kind::object; space();
            if (consume(L'}')) return v;
            do {
                space(); if (pos >= input.size() || input[pos] != L'"') break;
                std::wstring key = parse_string(); if (!consume(L':')) break;
                v.object_value.emplace(std::move(key), parse_value());
            } while (consume(L','));
            consume(L'}'); return v;
        }
        if (consume(L'[')) {
            v.kind = Value::Kind::array; space();
            if (consume(L']')) return v;
            do { v.array_value.push_back(parse_value()); } while (consume(L','));
            consume(L']'); return v;
        }
        if (input.compare(pos, 4, L"true") == 0) { pos += 4; v.kind = Value::Kind::boolean; v.boolean_value = true; return v; }
        if (input.compare(pos, 5, L"false") == 0) { pos += 5; v.kind = Value::Kind::boolean; return v; }
        if (input.compare(pos, 4, L"null") == 0) { pos += 4; return v; }
        const size_t start = pos;
        if (input[pos] == L'-') ++pos;
        while (pos < input.size() && (iswdigit(input[pos]) || input[pos] == L'.' || input[pos] == L'e' || input[pos] == L'E' || input[pos] == L'+' || input[pos] == L'-')) ++pos;
        if (pos > start) { v.kind = Value::Kind::number; v.number_value = wcstod(input.c_str() + start, nullptr); }
        return v;
    }
public:
    explicit Parser(const std::wstring& text) : input(text) {}
    Value parse() { return parse_value(); }
};
inline Value parse(const std::wstring& text) { return Parser(text).parse(); }
}
