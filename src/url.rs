//! URLs as sort keys. `https://news.example.com/a?b=1` becomes `com.example.news/a?b=1`, so the copies of a
//! page, the pages of a site and the subdomains of a domain are all next to each other on disk.

use url::Url;

/// Scheme, `www.`, fragment and final slash do not tell pages apart, so they are left out.
pub fn key(raw: &str) -> String {
    let Some((u, host)) = parse(raw) else {
        return raw.to_string();
    };
    let mut key = host + u.path().strip_suffix('/').unwrap_or(u.path());
    if u.path() == "/" {
        key += "/"; // so that every key has one after the host
    }
    if let Some(q) = u.query().filter(|q| !q.is_empty()) {
        key += "?";
        key += q;
    }
    if let Some(port) = u.port() {
        key += &format!(" :{port}"); // last, to keep all ports of a host together
    }
    key
}

/// A URL and its reversed host.
fn parse(raw: &str) -> Option<(Url, String)> {
    let u = Url::parse(raw).ok()?;
    let host = u.host_str()?;
    let host = host.strip_prefix("www.").unwrap_or(host).rsplit('.').collect::<Vec<_>>().join(".");
    Some((u, host))
}

/// The keys of a domain and its subdomains lie in this range, because `.` and `/` are neighbours in ASCII.
pub fn domain_range(domain: &str) -> (String, String) {
    let host = parse(&format!("https://{domain}")).map_or(domain.to_string(), |(_, host)| host);
    (format!("{host}."), format!("{host}0"))
}

/// `example.com` for `news.example.com`, and `example.co.uk` for `www.example.co.uk`.
pub fn site(raw: &str) -> String {
    let Some((_, host)) = parse(raw) else {
        return raw.to_string();
    };
    let labels: Vec<&str> = host.split('.').collect();
    let country = labels.len() > 2 && labels[0].len() == 2;
    let shared = country && ["co", "com", "org", "net", "ac", "gov"].contains(&labels[1]);
    let keep = labels.len().min(if shared { 3 } else { 2 });
    labels[..keep].iter().rev().copied().collect::<Vec<_>>().join(".")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys() {
        assert_eq!(key("HTTP://www.Example.com:80/A/#top"), "com.example/A");
        assert_eq!(key("https://example.com/A"), "com.example/A");
        assert_eq!(key("https://example.com"), "com.example/");
        assert_ne!(key("https://example.com/a"), key("https://example.com//a"));
        assert_ne!(key("https://example.com/a"), key("https://example.com:8443/a"));
        assert_ne!(key("https://example.com/a?id=1"), key("https://example.com/a?id=2"));
        assert_ne!(key("https://example.com/a"), key("https://example.com/A"));
        assert_eq!(key("not a url"), "not a url");
    }

    #[test]
    fn a_domain_covers_its_subdomains_and_nothing_else() {
        let (from, to) = domain_range("example.com");
        let inside = |u: &str| (from.as_str()..to.as_str()).contains(&key(u).as_str());
        assert!(inside("https://example.com/x") && inside("https://a.b.example.com:8443/x"));
        assert_eq!(domain_range("WWW.Example.com"), domain_range("example.com"));
        assert!(!inside("https://example.community/x") && !inside("https://example-2.com/x"));
    }

    #[test]
    fn sites() {
        assert_eq!(site("https://news.example.com/x"), "example.com");
        assert_eq!(site("https://www.example.co.uk/x"), "example.co.uk");
    }
}
