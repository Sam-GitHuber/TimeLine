/**
 * The People hub's "Find people" segment: look someone up by their full name, or
 * share your own link / QR code. Ported from the web's `FindPeople.jsx`.
 *
 * There is deliberately no list to browse. This is for finding people you
 * already know (docs/reference/connections.md § Finding people).
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { router } from 'expo-router';
import { useState } from 'react';
import {
  Alert,
  Pressable,
  Share,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import QRCode from 'react-native-qrcode-svg';

import { api, BASE_URL, serverMessage } from '@/api';
import { Avatar } from '@/components/Avatar';
import { ConnectButton } from '@/components/ConnectButton';
import { KeyboardAwareScroll } from '@/components/KeyboardAvoider';
import { colors, fontSize, radius, spacing } from '@/theme';

export function FindPeople() {
  return (
    <KeyboardAwareScroll
      style={styles.fill}
      contentContainerStyle={styles.content}
      keyboardShouldPersistTaps="handled"
    >
      <NameSearch />
      <MyInviteLink />
    </KeyboardAwareScroll>
  );
}

function NameSearch() {
  const [text, setText] = useState('');
  // What was last *submitted*. Searching on each keystroke would spend the rate
  // limit on half-typed names that can't match anything.
  const [name, setName] = useState('');
  const [needsBoth, setNeedsBoth] = useState(false);

  // Under ['users'] so the connection invalidations repaint the buttons.
  const query = useQuery({
    queryKey: ['users', 'search', name],
    queryFn: () => api.searchPeople(name),
    enabled: name !== '',
  });
  const people = query.data?.results;
  const disabled = !text.trim() || query.isFetching;

  function submit(typed: string) {
    if (!typed.trim() || query.isFetching) return;
    const words = typed.trim().split(/\s+/);
    setNeedsBoth(words.length < 2);
    if (words.length < 2) return;
    const next = words.join(' ');
    if (next === name) query.refetch();
    else setName(next);
  }

  return (
    <View>
      <Text style={styles.heading}>Search by name</Text>
      <View style={styles.searchRow}>
        <TextInput
          value={text}
          onChangeText={setText}
          // The event's own text: `text` can still be a letter behind when the
          // keyboard's Search key is pressed straight after typing.
          onSubmitEditing={(event) => submit(event.nativeEvent.text)}
          placeholder="First and last name"
          placeholderTextColor={colors.inkFaint}
          accessibilityLabel="First and last name"
          autoCapitalize="words"
          autoCorrect={false}
          returnKeyType="search"
          style={styles.input}
        />
        <Pressable
          onPress={() => submit(text)}
          disabled={disabled}
          accessibilityRole="button"
          accessibilityState={{ disabled }}
          style={({ pressed }) => [
            styles.primary,
            (pressed || disabled) && styles.dimmed,
          ]}
        >
          <Text style={styles.primaryLabel}>Search</Text>
        </Pressable>
      </View>

      {needsBoth ? (
        <Text style={styles.error} accessibilityRole="alert">
          Enter their first and last name.
        </Text>
      ) : null}
      {query.isError ? (
        <Text style={styles.error} accessibilityRole="alert">
          {serverMessage(query.error, 'Couldn’t search just now.')}
        </Text>
      ) : null}
      {people?.length === 0 && !query.isError ? (
        <Text style={styles.note}>
          No one found called {name}. Check the spelling, or ask them for their
          link.
        </Text>
      ) : null}
      {people?.map((person) => (
        <View key={person.id} style={styles.person}>
          <Pressable
            onPress={() => router.push(`/u/${person.id}`)}
            accessibilityRole="button"
            accessibilityLabel={`${person.display_name}'s profile`}
            style={styles.personMain}
          >
            <Avatar user={person} size="md" />
            <Text style={styles.personName} numberOfLines={1}>
              {person.display_name}
            </Text>
          </Pressable>
          <ConnectButton
            userId={person.id}
            displayName={person.display_name}
            connectionStatus={person.connection_status}
          />
        </View>
      ))}
    </View>
  );
}

function MyInviteLink() {
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey: ['inviteLink'], queryFn: api.getInviteLink });
  const reset = useMutation({
    mutationFn: api.resetInviteLink,
    onSuccess: (data) => queryClient.setQueryData(['inviteLink'], data),
    onError: (error) =>
      Alert.alert(
        'Couldn’t reset your link',
        serverMessage(error, 'Your current link still works. Try again.')
      ),
  });

  const url = query.data ? `${BASE_URL}/i/${query.data.code}` : null;

  function share() {
    if (!url) return;
    // `message`, not iOS's `url`: it's the one field both platforms accept, and
    // Messages still turns the address into a link. Rejects if the sheet can't
    // open; the link is on screen either way.
    Share.share({ message: url }).catch(() => {});
  }

  function confirmReset() {
    Alert.alert(
      'Get a new link?',
      'Your current link and QR code will stop working.',
      [
        { text: 'Cancel', style: 'cancel' },
        {
          text: 'Get a new link',
          style: 'destructive',
          onPress: () => reset.mutate(),
        },
      ]
    );
  }

  return (
    <View>
      <Text style={styles.heading}>Your link</Text>
      {url ? (
        <View style={styles.card}>
          {/* Drawn on the phone: an online QR service would see every link.
              Black on white with a quiet margin is what cameras read best. */}
          <View accessible accessibilityRole="image" accessibilityLabel="Your QR code">
            <QRCode value={url} size={200} ecl="M" quietZone={16} />
          </View>
          <Text style={styles.url} selectable>
            {url}
          </Text>
          <Pressable
            onPress={share}
            accessibilityRole="button"
            style={({ pressed }) => [styles.primary, pressed && styles.dimmed]}
          >
            <Text style={styles.primaryLabel}>Share link</Text>
          </Pressable>
          <Pressable
            onPress={confirmReset}
            disabled={reset.isPending}
            accessibilityRole="button"
            hitSlop={8}
          >
            <Text style={styles.quiet}>
              {reset.isPending ? 'Resetting…' : 'Reset link'}
            </Text>
          </Pressable>
        </View>
      ) : query.isError ? (
        <>
          <Text style={styles.error}>
            {serverMessage(query.error, 'Couldn’t load your link.')}
          </Text>
          <Pressable
            onPress={() => query.refetch()}
            accessibilityRole="button"
            hitSlop={8}
          >
            <Text style={styles.retry}>Try again</Text>
          </Pressable>
        </>
      ) : (
        <Text style={styles.note}>Loading your link…</Text>
      )}
    </View>
  );
}

const styles = StyleSheet.create({
  fill: { flex: 1 },
  content: { padding: spacing.md, paddingBottom: spacing.xxl, gap: spacing.xl },
  heading: { fontSize: fontSize.base, fontWeight: '700', color: colors.ink },
  note: {
    marginTop: spacing.md,
    fontSize: fontSize.sm,
    lineHeight: 20,
    color: colors.inkSoft,
  },
  error: { marginTop: spacing.sm, fontSize: fontSize.sm, color: colors.danger },
  retry: {
    marginTop: spacing.sm,
    fontSize: fontSize.sm,
    fontWeight: '600',
    color: colors.accentDeep,
  },
  searchRow: { flexDirection: 'row', gap: spacing.sm, marginTop: spacing.sm },
  input: {
    flex: 1,
    minWidth: 0,
    paddingHorizontal: spacing.md,
    paddingVertical: spacing.sm + 2,
    borderRadius: radius.md,
    borderWidth: 1,
    borderColor: colors.lineStrong,
    backgroundColor: colors.raised,
    fontSize: fontSize.base,
    color: colors.ink,
  },
  primary: {
    justifyContent: 'center',
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.sm + 2,
    borderRadius: radius.pill,
    backgroundColor: colors.accent,
  },
  primaryLabel: { fontSize: fontSize.sm, fontWeight: '600', color: '#ffffff' },
  dimmed: { opacity: 0.5 },
  person: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.md,
    paddingVertical: spacing.md - 2,
    borderBottomWidth: 1,
    borderBottomColor: colors.line,
  },
  personMain: {
    flex: 1,
    minWidth: 0,
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.md,
  },
  personName: {
    flex: 1,
    fontSize: fontSize.base,
    fontWeight: '600',
    color: colors.ink,
  },
  card: {
    marginTop: spacing.md,
    padding: spacing.lg,
    alignItems: 'center',
    gap: spacing.md,
    borderRadius: radius.lg,
    borderWidth: 1,
    borderColor: colors.line,
    backgroundColor: '#ffffff',
  },
  url: { fontSize: fontSize.sm, color: colors.inkSoft, textAlign: 'center' },
  quiet: { fontSize: fontSize.sm, color: colors.inkFaint },
});
