//! Numbers and strings as bytes. A posting list is mostly small numbers, so blocks of 128 are packed at the bit width
//! that makes the block smallest, and the few numbers that do not fit are patched in afterwards.

pub const BLOCK: usize = 128;

pub fn put_varint(out: &mut Vec<u8>, mut v: u64) {
    while v >= 128 {
        out.push(v as u8 | 128);
        v >>= 7;
    }
    out.push(v as u8);
}

/// Reads a varint and moves `at` past it.
pub fn varint(bytes: &[u8], at: &mut usize) -> u64 {
    let (mut v, mut shift) = (0, 0);
    loop {
        let b = bytes[*at];
        *at += 1;
        v |= ((b & 127) as u64) << shift;
        if b < 128 {
            return v;
        }
        shift += 7;
    }
}

fn varint_len(v: u32) -> usize {
    (32 - (v | 1).leading_zeros() as usize).div_ceil(7)
}

/// Layout: width, number of patches, 16 * width bytes, then (position, high bits) per patch.
pub fn pack(values: &[u32; BLOCK], out: &mut Vec<u8>) {
    let patches = |width: u32| values.iter().enumerate().filter(move |(_, v)| (**v as u64) >> width != 0);
    let size = |width: u32| {
        16 * width as usize
            + patches(width).map(|(_, v)| 1 + varint_len((*v as u64 >> width) as u32)).sum::<usize>()
    };
    let width = (0..=32).min_by_key(|w| size(*w)).unwrap();
    out.push(width as u8);
    out.push(patches(width).count() as u8);
    let (mut bits, mut held) = (0u64, 0);
    for v in values {
        bits |= (*v as u64 & ((1 << width) - 1)) << held;
        held += width;
        while held >= 8 {
            out.push(bits as u8);
            bits >>= 8;
            held -= 8;
        }
    }
    for (i, v) in patches(width) {
        out.push(i as u8);
        put_varint(out, *v as u64 >> width);
    }
}

pub fn unpack(bytes: &[u8], at: &mut usize, values: &mut [u32; BLOCK]) {
    let (width, patches) = (bytes[*at] as usize, bytes[*at + 1]);
    *at += 2;
    let packed = &bytes[*at..*at + 16 * width];
    *at += 16 * width;
    macro_rules! by_width {
        ($($w:literal)*) => { match width { $($w => unpack_width::<$w>(packed, values),)* _ => values.fill(0) } };
    }
    by_width!(1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32);
    for _ in 0..patches {
        let i = bytes[*at] as usize;
        *at += 1;
        values[i] |= (varint(bytes, at) as u32) << width;
    }
}

/// Knowing the width when compiling makes this several times faster.
fn unpack_width<const W: usize>(packed: &[u8], values: &mut [u32; BLOCK]) {
    // 8 numbers take exactly W bytes.
    for (bytes, out) in packed.as_chunks::<W>().0.iter().zip(values.as_chunks_mut::<8>().0) {
        let mut word = [0u8; 40];
        word[..W].copy_from_slice(bytes);
        for (i, v) in out.iter_mut().enumerate() {
            let bit = i * W;
            let part = u64::from_le_bytes(word[bit / 8..bit / 8 + 8].try_into().unwrap());
            *v = (part >> (bit % 8) & ((1 << W) - 1)) as u32;
        }
    }
}

pub fn put_str(out: &mut Vec<u8>, s: &str) {
    put_varint(out, s.len() as u64);
    out.extend(s.as_bytes());
}

pub fn get_str(bytes: &[u8], at: &mut usize) -> String {
    let n = varint(bytes, at) as usize;
    *at += n;
    String::from_utf8_lossy(&bytes[*at - n..*at]).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_survive_a_round_trip() {
        let mut x = 7u32;
        for case in 0..2000 {
            let mut values = [0; BLOCK];
            for v in &mut values {
                x = x.wrapping_mul(1664525).wrapping_add(1013904223);
                *v = if x >> 28 == 0 { x } else { (x >> 4) >> (28 - case % 29) };
            }
            let (mut bytes, mut got, mut at) = (vec![], [0; BLOCK], 0);
            pack(&values, &mut bytes);
            unpack(&bytes, &mut at, &mut got);
            assert_eq!((values, bytes.len()), (got, at));
        }
    }
}
