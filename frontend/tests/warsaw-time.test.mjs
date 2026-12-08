import test from 'node:test';
import assert from 'node:assert/strict';
import {warsawInput, warsawInstant, warsawOccurrence} from '../src/warsawTime.ts';

test('Warsaw winter, summer and midnight round-trip independently from device zone', () => {
    for (const [wall, utc] of [
        ['2027-01-20T11:10', '2027-01-20T10:10:00.000Z'],
        ['2027-07-20T11:10', '2027-07-20T09:10:00.000Z'],
        ['2027-01-20T00:00', '2027-01-19T23:00:00.000Z'],
    ]) {
        assert.equal(warsawInstant(wall, ''), utc);
        assert.equal(warsawInput(utc), wall);
        assert.equal(warsawOccurrence(utc), '');
    }
});

test('rejects invalid date and missing Warsaw time and requires explicit repeated-hour choice', () => {
    assert.throws(() => warsawInstant('2027-02-29T02:30', ''), /poprawną/);
    assert.throws(() => warsawInstant('2027-03-28T02:30', ''), /nie istnieje/);
    assert.throws(() => warsawInstant('2027-10-31T02:30', ''), /dwa razy/);
    for (const [fold, utc] of [['0','2027-10-31T00:30:00.000Z'],['1','2027-10-31T01:30:00.000Z']]) {
        assert.equal(warsawInstant('2027-10-31T02:30', fold), utc);
        assert.equal(warsawInput(utc), '2027-10-31T02:30');
        assert.equal(warsawOccurrence(utc), fold);
    }
});
